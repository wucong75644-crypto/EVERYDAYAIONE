"""定时任务企微投递 Worker 的断线恢复契约。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.scheduler.delivery_worker import (
    ScheduledTaskDeliveryClaim,
    ScheduledTaskDeliveryWorker,
)
from services.wecom.delivery_sender import WecomDeliveryItem


@pytest.fixture(autouse=True)
def _authorize(monkeypatch):
    scope = AsyncMock()
    monkeypatch.setattr("services.scheduler.delivery_worker.scheduled_scope", scope)
    return scope


class _Call:
    def __init__(self, data):
        self._data = data

    async def execute(self):
        return SimpleNamespace(data=self._data)


class _DB:
    def __init__(self, outcomes):
        self.outcomes = {name: list(values) for name, values in outcomes.items()}
        self.calls = []
        self.accepted = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        if name == "delivery_item_evidence" and name not in self.outcomes:
            state = params["p_state"]
            if state == "reserved" and params["p_item_key"] in self.accepted:
                return _Call({"outcome": "accepted"})
            return _Call({"outcome": state, "reservation_token": "f040e969-e381-4182-b3cb-ea6320472e03"})
        return _Call(self.outcomes[name].pop(0))


def _claim():
    return {
        "outcome": "claimed", "delivery_evidence": {}, "delivery_id": "delivery", "run_id": "run",
        "delivery_kind": "result", "lease_token": "lease", "org_id": "org",
        "target_context": {"type": "wecom_group", "chatid": "chat"},
        "payload": {"text": "日报", "files": []},
    }


def test_claim_rejects_missing_delivery_fencing_data():
    with pytest.raises(RuntimeError, match="CLAIM_INVALID"):
        ScheduledTaskDeliveryClaim.from_result({"outcome": "claimed"})


@pytest.mark.asyncio
async def test_worker_completes_only_after_wecom_sender_accepts_message():
    db = _DB({
        "claim_scheduled_task_delivery": [_claim()],
        "complete_scheduled_task_delivery": [{"outcome": "delivered"}],
    })
    sender = MagicMock()
    sender.send_receipt = AsyncMock(return_value="accepted")

    assert await ScheduledTaskDeliveryWorker(db, sender).run_once() is True

    sender.send_receipt.assert_awaited_once()
    context, item = sender.send_receipt.call_args.args
    assert context == {"org_id": "org", "transport": "smart_robot", "chatid": "chat"}
    assert item.content == "日报"
    assert db.calls[-1][0] == "complete_scheduled_task_delivery"


@pytest.mark.asyncio
async def test_worker_records_retry_when_ws_is_unavailable():
    db = _DB({
        "claim_scheduled_task_delivery": [_claim()],
        "fail_scheduled_task_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    sender.send_receipt = AsyncMock(return_value="retryable")

    await ScheduledTaskDeliveryWorker(db, sender).run_once()

    assert db.calls[-1][0] == "fail_scheduled_task_delivery"
    assert "WECOM_WS_UNAVAILABLE" in db.calls[-1][1]["p_error"]


@pytest.mark.asyncio
async def test_worker_keeps_running_after_empty_outbox():
    worker = ScheduledTaskDeliveryWorker(
        _DB({"claim_scheduled_task_delivery": [{"outcome": "empty"}]}),
        MagicMock(),
    )

    assert await worker.run_once() is False


@pytest.mark.asyncio
async def test_worker_uses_shared_wecom_structured_fallback_for_content_blocks():
    claim = _claim()
    claim["payload"] = {
        "text": "日报",
        "files": [],
        "content": [
            {"type": "text", "text": "日报"},
            {
                "type": "table",
                "columns": ["平台", "有效订单"],
                "rows": [{"平台": "京东", "有效订单": 114}],
            },
        ],
    }
    db = _DB({
        "claim_scheduled_task_delivery": [claim],
        "complete_scheduled_task_delivery": [{"outcome": "delivered"}],
    })
    sender = MagicMock()
    sender.build_items.return_value = [WecomDeliveryItem(
        key="table:1", kind="text", content="### 数据表格\n| 平台 | 有效订单 |",
    )]
    sender.send_receipt = AsyncMock(return_value="accepted")

    assert await ScheduledTaskDeliveryWorker(db, sender).run_once() is True

    sender.build_items.assert_called_once()
    assert sender.send_receipt.call_args.args[1].content.startswith("### 数据表格")


def _web_db(outcome="saved", revoke_at=None):
    claim = _claim()
    claim["target_context"] = {"type": "web", "user_id": "user", "conversation_id": "original"}
    claim["payload"]["content"] = [{"type": "text", "text": "日报"}]
    db = _DB({
        "claim_scheduled_task_delivery": [claim],
        "complete_scheduled_task_delivery": [{"outcome": "delivered"}],
        "fail_scheduled_task_delivery": [{"outcome": "retry_scheduled"}],
    })
    db.pool = MagicMock()
    conn = MagicMock()
    db.pool.connection.return_value.__aenter__.return_value = conn
    cursor = conn.cursor.return_value.__aenter__.return_value
    rows = []
    for step in range(3):
        rows.extend([{"task_id": "task"}, {"id": "original"}])
        if step == revoke_at:
            rows.append(None)
            break
        rows.append(dict(id="task", user_id="user", org_id="org", definition_snapshot=None,
                         origin_conversation_id="original", push_target={}))
        rows.append({"result": {"outcome": outcome, "message_id": "delivery"}} if not step else {"id": "delivery"})
    cursor.fetchone = AsyncMock(side_effect=rows)
    cursor.execute = AsyncMock()
    return db, cursor


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['saved', 'existing'])
async def test_web_outbox_saves_before_ack_and_never_calls_wecom_sender(monkeypatch, outcome):
    db, cursor = _web_db(outcome)
    from services.websocket_manager import ws_manager
    send = AsyncMock()
    monkeypatch.setattr(ws_manager, 'send_to_user', send)
    sender = MagicMock()
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    assert [name for name, _ in db.calls] == ["claim_scheduled_task_delivery", "complete_scheduled_task_delivery"]
    queries = [call.args[0] for call in cursor.execute.await_args_list]
    assert "FOR UPDATE" in queries[0] and "FOR UPDATE" in queries[1]
    assert "FOR SHARE" in queries[2] and "save_scheduled_web_delivery" in queries[3]
    assert db.pool.connection.call_count == (3 if outcome == "saved" else 2)
    sender.send_receipt.assert_not_called()
    assert send.call_args_list[0].args[1]['conversation_id'] == 'original'
    assert send.await_count == (2 if outcome == 'saved' else 1)


@pytest.mark.asyncio
async def test_inaccessible_web_conversation_retries_without_ack_or_fallback(monkeypatch):
    db, _ = _web_db("conversation_unavailable")
    sender = MagicMock()
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    assert db.calls[-1][0] == 'fail_scheduled_task_delivery'
    assert not any(name == 'complete_scheduled_task_delivery' for name, _ in db.calls)
    sender.send_receipt.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("receipt", "expected"), [
    ("unknown", "unknown"), ("rejected", "rejected"), (True, "unknown"),
    (False, "unknown"), (TimeoutError(), "unknown"), (ConnectionError(), "unknown"),
])
async def test_no_automatic_retry_without_proof_of_non_send(receipt, expected):
    db = _DB({"claim_scheduled_task_delivery": [_claim()]})
    sender = MagicMock()
    sender.send_receipt = AsyncMock(side_effect=[receipt])
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    assert [p["p_state"] for _, p in db.calls[1:]] == ["reserved", expected]
    assert db.calls[-1][1]["p_reservation_token"] == "f040e969-e381-4182-b3cb-ea6320472e03"


@pytest.mark.asyncio
async def test_retry_only_pending_and_keep_original_target():
    claim = _claim()
    claim["payload"]["content"] = [{"type": "text", "text": "a"}, {"type": "image", "url": "b"}]
    db = _DB({
        "claim_scheduled_task_delivery": [claim],
        "complete_scheduled_task_delivery": [{"outcome": "delivered"}],
    })
    db.accepted = ["text"]
    sender = MagicMock()
    sender.build_items.return_value = [
        WecomDeliveryItem("text", "text", "a"), WecomDeliveryItem("image", "image", "b"),
    ]
    sender.send_receipt = AsyncMock(return_value="accepted")
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    sender.send_receipt.assert_awaited_once()
    assert sender.send_receipt.call_args.args[1].key == "image"
    assert db.calls[-1][0] == "complete_scheduled_task_delivery"
    for _, params in db.calls[1:-1]:
        assert params["p_target_context"].obj == claim["target_context"]
        assert params["p_items"].obj == ["text", "image"]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{}, {"text": " ", "files": [{}]}, {"content": []}])
async def test_empty_delivery_never_reserved(payload):
    db = _DB({
        "claim_scheduled_task_delivery": [dict(_claim(), payload=payload)],
        "fail_scheduled_task_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    sender.send_receipt.assert_not_called()
    assert [name for name, _ in db.calls] == ["claim_scheduled_task_delivery", "fail_scheduled_task_delivery"]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["user_id", "org_id", "id", "push_target"])
async def test_original_definition_must_match_live_authority(monkeypatch, changed):
    from services.wecom.delivery_scope import scheduled_scope

    claim = ScheduledTaskDeliveryClaim.from_result(_claim())
    row = dict(id="task", user_id="owner", org_id="org", push_target=claim.target_context)
    row["definition_snapshot"] = dict(row, **{changed: "other"})
    monkeypatch.setattr("services.wecom.delivery_scope._authorized_row", AsyncMock(return_value=row))
    with pytest.raises(PermissionError):
        await scheduled_scope(object(), claim)

@pytest.mark.asyncio
@pytest.mark.parametrize("step", [0, 1, 2])
async def test_web_revoked_before_save_or_each_online_hint(monkeypatch, step):
    from services.websocket_manager import ws_manager

    db, cursor = _web_db(revoke_at=step)
    send = AsyncMock()
    monkeypatch.setattr(ws_manager, "send_to_user", send)
    sender = MagicMock()
    await ScheduledTaskDeliveryWorker(db, sender).run_once()
    assert send.await_count == max(0, step - 1)
    assert sum("save_scheduled_web_delivery" in call.args[0]
               for call in cursor.execute.await_args_list) == int(step > 0)
    assert db.calls[-1][0] == ("complete_scheduled_task_delivery" if step else "fail_scheduled_task_delivery")
    sender.send_receipt.assert_not_called()


def test_web_explicit_recipient_and_owner_origin_are_independent():
    from services.wecom.delivery_scope import _web_recipient_allowed

    target = dict(type="web", user_id="recipient", conversation_id="original")
    row = dict(id="task", org_id="org", user_id="owner", origin_conversation_id="owner-chat",
               push_target=dict(type="multi", targets=[target]), definition_snapshot=None)
    assert _web_recipient_allowed(row, target)
    assert not _web_recipient_allowed(row, dict(target, conversation_id="other"))
    assert not _web_recipient_allowed(dict(row, push_target={}), target)
    assert _web_recipient_allowed(row, dict(target, user_id="owner", conversation_id="owner-chat"))
