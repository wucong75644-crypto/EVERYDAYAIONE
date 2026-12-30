"""WecomDeliveryWorker 租约、检查点和重试测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.wecom.delivery_sender import WecomDeliveryItem
from services.wecom.delivery_worker import WecomDeliveryClaim, WecomDeliveryWorker


@pytest.fixture(autouse=True)
def _authorize(monkeypatch):
    scope = AsyncMock()
    monkeypatch.setattr("services.wecom.delivery_worker.conversation_scope", scope)
    return scope


class _Call:
    def __init__(self, data):
        self._data = data

    async def execute(self):
        return SimpleNamespace(data=self._data)


class _Query:
    def __init__(self, data):
        self._data = data

    def select(self, _fields):
        return self

    def eq(self, _field, _value):
        return self

    def maybe_single(self):
        return self

    async def execute(self):
        return SimpleNamespace(data=self._data)


class _DB:
    def __init__(self, outcomes, task=None, message=None):
        self.outcomes = {name: list(values) for name, values in outcomes.items()}
        self.task = task or {
            "id": "task", "status": "completed",
            "assistant_message_id": "message",
            "input_message_id": "input-message",
        }
        self.message = message or {
            "id": "message", "content": [{"type": "text", "text": "完成"}],
        }
        self.calls = []
        self.accepted = next(iter(outcomes.get("claim_conversation_delivery", [])), {}).get("delivered_items", [])

    def rpc(self, name, params):
        self.calls.append((name, params))
        if name == "delivery_item_evidence" and name not in self.outcomes:
            state = params["p_state"]
            if state == "reserved" and params["p_item_key"] in self.accepted:
                return _Call({"outcome": "accepted"})
            return _Call({"outcome": state, "reservation_token": "f040e969-e381-4182-b3cb-ea6320472e03"})
        return _Call(self.outcomes[name].pop(0))

    def table(self, name):
        return _Query(self.task if name == "tasks" else self.message)


def _claim(delivered=None, delivery_kind="assistant_terminal"):
    return {
        "outcome": "claimed", "delivery_evidence": {}, "delivery_id": "delivery", "task_id": "task",
        "delivery_kind": delivery_kind,
        "lease_token": "token", "target_context": {
            "org_id": "org", "transport": "smart_robot", "chatid": "chat",
        },
        "delivered_items": delivered or [],
    }


def test_claim_rejects_missing_fencing_data():
    with pytest.raises(RuntimeError, match="CLAIM_INVALID"):
        WecomDeliveryClaim.from_result({"outcome": "claimed"})


def test_worker_rejects_invalid_timing_and_attempts():
    with pytest.raises(ValueError, match="timing"):
        WecomDeliveryWorker(object(), MagicMock(), lease_seconds=10)
    with pytest.raises(ValueError, match="attempts"):
        WecomDeliveryWorker(object(), MagicMock(), max_attempts=0)


@pytest.mark.asyncio
async def test_worker_checkpoints_each_item_then_completes():
    db = _DB({
        "claim_conversation_delivery": [_claim()],
        "renew_conversation_delivery": [
            {"outcome": "renewed"}, {"outcome": "renewed"},
        ],
        "complete_conversation_delivery": [{"outcome": "delivered"}],
    })
    sender = MagicMock()
    sender.build_items.side_effect = lambda task, message, _context, **_kwargs: [
        WecomDeliveryItem("text:0", "text", "A"),
        WecomDeliveryItem("image:1", "image", "url"),
    ]
    sender.send_receipt = AsyncMock(return_value="accepted")

    assert await WecomDeliveryWorker(db, sender).run_once() is True

    assert sender.send_receipt.await_count == 2
    complete = [call for call in db.calls if call[0].startswith("complete_")][0]
    assert complete[1]["p_delivered_items"].obj == ["image:1", "text:0"]


@pytest.mark.asyncio
async def test_worker_skips_checkpointed_item_after_retry():
    db = _DB({
        "claim_conversation_delivery": [_claim(["text:0"])],
        "renew_conversation_delivery": [{"outcome": "renewed"}],
        "complete_conversation_delivery": [{"outcome": "delivered"}],
    })
    sender = MagicMock()
    sender.build_items.side_effect = lambda task, message, _context, **_kwargs: [
        WecomDeliveryItem("text:0", "text", "A"),
        WecomDeliveryItem("image:1", "image", "url"),
    ]
    sender.send_receipt = AsyncMock(return_value="accepted")

    await WecomDeliveryWorker(db, sender).run_once()

    sender.send_receipt.assert_awaited_once()
    assert sender.send_receipt.call_args.args[1].key == "image:1"


@pytest.mark.asyncio
async def test_worker_never_completes_when_sender_skips_chart_only_message():
    db = _DB({
        "claim_conversation_delivery": [_claim(["text:0"])],
        "fail_conversation_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    sender.build_items.return_value = []
    sender.send_receipt = AsyncMock(return_value="accepted")

    await WecomDeliveryWorker(db, sender).run_once()

    sender.send_receipt.assert_not_awaited()
    assert db.calls[-1][0] == "fail_conversation_delivery"
    assert db.calls[-1][1]["p_delivered_items"].obj == ["text:0"]


@pytest.mark.asyncio
async def test_worker_schedules_retry_with_saved_checkpoints_on_send_failure():
    db = _DB({
        "claim_conversation_delivery": [_claim(["text:0"])],
        "fail_conversation_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    sender.build_items.side_effect = lambda task, message, _context, **_kwargs: [
        WecomDeliveryItem("text:0", "text", "A"),
        WecomDeliveryItem("image:1", "image", "url"),
    ]
    sender.send_receipt = AsyncMock(return_value="retryable")

    await WecomDeliveryWorker(db, sender).run_once()

    failed = [call for call in db.calls if call[0].startswith("fail_")][0]
    assert failed[1]["p_delivered_items"].obj == ["text:0"]


@pytest.mark.asyncio
async def test_worker_stops_when_checkpoint_ownership_is_lost():
    db = _DB({
        "claim_conversation_delivery": [_claim()],
        "delivery_item_evidence": [{"outcome": "ownership_lost"}],
    })
    sender = MagicMock()
    sender.build_items.side_effect = lambda task, message, _context, **_kwargs: [
        WecomDeliveryItem("text:0", "text", "A"),
    ]
    sender.send_receipt = AsyncMock(return_value="accepted")

    await WecomDeliveryWorker(db, sender).run_once()

    assert not any(name.startswith("fail_") for name, _ in db.calls)
    assert not any(name.startswith("complete_") for name, _ in db.calls)


@pytest.mark.asyncio
async def test_worker_returns_false_when_outbox_is_empty():
    db = _DB({"claim_conversation_delivery": [{"outcome": "empty"}]})
    sender = MagicMock()

    assert await WecomDeliveryWorker(db, sender).run_once() is False


@pytest.mark.asyncio
async def test_worker_loads_input_message_for_web_user_delivery():
    db = _DB({
        "claim_conversation_delivery": [
            _claim(delivery_kind="web_user_message")
        ],
        "renew_conversation_delivery": [{"outcome": "renewed"}],
        "complete_conversation_delivery": [{"outcome": "delivered"}],
    })
    db.message["id"] = "input-message"
    sender = MagicMock()
    sender.build_items.return_value = [
        WecomDeliveryItem("web-user:text", "text", "来自 Web：\n天气")
    ]
    sender.send_receipt = AsyncMock(return_value="accepted")

    await WecomDeliveryWorker(db, sender).run_once()

    assert sender.build_items.call_args.kwargs == {
        "delivery_kind": "web_user_message"
    }
    assert sender.build_items.call_args.args[1]["id"] == "input-message"


def test_claim_rejects_unknown_delivery_kind():
    with pytest.raises(RuntimeError, match="CLAIM_INVALID"):
        WecomDeliveryClaim.from_result(_claim(delivery_kind="unknown"))


@pytest.mark.asyncio
async def test_worker_scan_error_isolated_from_main_loop():
    worker = WecomDeliveryWorker(object(), MagicMock())
    worker.run_once = AsyncMock(side_effect=ConnectionError("db down"))

    assert await worker._run_safely() is False


@pytest.mark.asyncio
async def test_worker_start_stops_after_current_poll_cycle():
    worker = WecomDeliveryWorker(object(), MagicMock())
    worker._run_safely = AsyncMock(return_value=False)

    async def stop_during_wait():
        await worker.stop()

    worker._wait_for_next_poll = AsyncMock(side_effect=stop_during_wait)

    await worker.start()

    worker._run_safely.assert_awaited_once()


@pytest.mark.asyncio
async def test_worker_renew_rejects_lost_fencing_token():
    db = _DB({
        "renew_conversation_delivery": [{"outcome": "ownership_lost"}],
    })
    worker = WecomDeliveryWorker(db, MagicMock())
    claim = WecomDeliveryClaim.from_result(_claim())

    with pytest.raises(Exception) as error:
        await worker._renew(claim)

    assert type(error.value).__name__ == "_DeliveryOwnershipLost"


@pytest.mark.asyncio
@pytest.mark.parametrize("reservation", [
    {"outcome": "reserved"}, {"outcome": "reserved", "reservation_token": "bad"},
    {"outcome": "ownership_lost"}, {"outcome": "conflict"}, {"outcome": "invalid"},
    None,
])
async def test_no_send_without_current_reservation(reservation):
    db = _DB({
        "claim_conversation_delivery": [_claim()],
        "delivery_item_evidence": [reservation],
    })
    sender = MagicMock()
    sender.build_items.return_value = [WecomDeliveryItem("text", "text", "A")]
    await WecomDeliveryWorker(db, sender).run_once()
    sender.send_receipt.assert_not_called()
    assert [name for name, _ in db.calls] == ["claim_conversation_delivery", "delivery_item_evidence"]


@pytest.mark.asyncio
async def test_lost_ack_does_not_submit_a_second_item_or_fail():
    db = _DB({
        "claim_conversation_delivery": [_claim()],
        "delivery_item_evidence": [
            {"outcome": "reserved", "reservation_token": "f040e969-e381-4182-b3cb-ea6320472e03"},
            {"outcome": "ownership_lost"},
        ],
    })
    sender = MagicMock()
    sender.build_items.return_value = [WecomDeliveryItem(str(i), "text", "A") for i in range(2)]
    sender.send_receipt = AsyncMock(return_value="accepted")
    await WecomDeliveryWorker(db, sender).run_once()
    sender.send_receipt.assert_awaited_once()
    assert [p["p_state"] for _, p in db.calls[1:]] == ["reserved", "accepted"]


@pytest.mark.asyncio
async def test_permission_rechecked_per_item_and_error_text_not_stored(_authorize):
    db = _DB({
        "claim_conversation_delivery": [_claim()],
        "fail_conversation_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    sender.build_items.return_value = [WecomDeliveryItem(str(i), "text", "A") for i in range(2)]
    sender.send_receipt = AsyncMock(return_value="accepted")
    _authorize.side_effect = [None, PermissionError("private detail")]
    await WecomDeliveryWorker(db, sender).run_once()
    sender.send_receipt.assert_awaited_once()
    assert db.calls[-1][1]["p_delivered_items"].obj == ["0"]
    assert "private detail" not in db.calls[-1][1]["p_error"]


def test_distinct_sources_versions_and_manifest():
    from services.wecom.delivery_evidence import conversation_version, scheduled_version

    task = {"id": "task"}
    message = {"id": "m", "content": [{"type": "text", "text": "A"}]}
    assert len({
        conversation_version(task, "assistant_terminal", message),
        conversation_version(task, "web_user_message", message),
        conversation_version(task, "assistant_terminal", dict(message, content=[])),
        conversation_version(task, "assistant_terminal", dict(message, context_revision=1)),
        scheduled_version("task", "result", message),
        scheduled_version("task", "owner_alert", message),
        scheduled_version("task", "result", dict(message, content=[])),
    }) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("transport,kind,state,reason", [
    ("app", "file", "retryable", "WECOM_APP_FILE_NOT_SENT"),
    ("app", "text", "retryable", "WECOM_APP_MESSAGE_NOT_SENT"),
    ("smart_robot", "text", "retryable", "WECOM_WS_UNAVAILABLE"),
    ("app", "file", "unknown", None),
    ("app", "file", "rejected", None),
])
async def test_retry_error_preserves_transport_and_confirmed_non_send(transport, kind, state, reason):
    claim = _claim()
    claim["target_context"]["transport"] = transport
    db = _DB({
        "claim_conversation_delivery": [claim],
        "fail_conversation_delivery": [{"outcome": "retry_scheduled"}],
    })
    sender = MagicMock()
    sender.build_items.return_value = [WecomDeliveryItem("item", kind, "private-ref")]
    sender.send_receipt = AsyncMock(return_value=state)
    await WecomDeliveryWorker(db, sender).run_once()
    errors = [params["p_error"] for name, params in db.calls if name == "fail_conversation_delivery"]
    assert errors == ([reason] if reason else [])
    assert [p["p_state"] for n, p in db.calls if n == "delivery_item_evidence"] == ["reserved", state]
    sender.send_receipt.assert_awaited_once()
