import asyncio
import pytest
from services.message_utils import format_message
from schemas.websocket_builders import build_content_block_add, build_message_done, build_subscribed
from tests.test_chat_actor_sink import _DeliveryStore, _WebSocket, _DB, _delivery, ActorWebSink

def step(**kw):
    return dict({"type":"tool_step","tool_name":"code_execute","tool_call_id":"one","status":"completed",
                 "input":"private-input","code":"private-code","output":"private-output"}, **kw)

def message(parts):
    return dict(id="m", conversation_id="c", content=parts, role="assistant", created_at="today")


def test_history_and_replay_close_the_whole_restricted_call_without_changing_indices():
    preview = step()
    end = step(business_facts=dict(restricted=True, source_ref="private-ref"), _workspace_sources="private")
    other = step(tool_call_id="other", output="ok", input="", code="")
    parts = [preview, other, end, {"type":"text","text":"ok"}]
    event = {"event_type":"content_block_add","payload":{"block":preview}}
    for public in (format_message(message(parts)),
                   build_message_done("t","c",message(parts)),
                   build_subscribed("t", accumulated_blocks=[end], events=[event])):
        assert "private" not in str(public)
    projected = format_message(message(parts))["content"]
    assert len(projected)==4 and projected[1]==other and projected[3]==parts[3]
    assert projected[0]["business_facts"]["restricted"] is True
    assert preview["code"]=="private-code" and end["_workspace_sources"]=="private"


@pytest.mark.parametrize("kw", [
    dict(execution_status="not_started"), dict(execution_status="confirmation_required"),
    dict(business_facts={"submission_state":"confirmation_required"}),
    dict(status=None), dict(status="error"), dict(_workspace_sources={"file":"private"}),
    dict(business_facts={"restricted":True}),
])
def test_steps_close_previews_at_both_public_boundaries(kw):
    block = step(**kw)
    assert "private" not in str(build_content_block_add("t","c","m",block))
    assert "private" not in str(format_message(message([block])))
    assert "private" in str(block)


@pytest.mark.asyncio
async def test_delivery_log_and_snapshot_do_not_store_preview():
    store = _DeliveryStore()
    sink = ActorWebSink(_DB([]), _delivery(), asyncio.Event(), _WebSocket(), delivery_store=store)
    await sink.start()
    await sink.on_block(step(status="running",execution_status="not_started"))
    await sink.on_block_update(step(business_facts={"restricted":True}))
    assert "private" not in str(store.events)
    assert "private" not in str(store.snapshots)


def test_failed_image_diagnostic_is_not_display_text():
    part = {"type": "image", "failed": True, "error_code": "FAILED", "error": "private-provider"}
    output = format_message(message([part]))["content"][0]
    assert output == {**part, "error": "生成失败"}
    assert part["error"] == "private-provider"


@pytest.mark.asyncio
async def test_search_does_not_expose_match_from_removed_step():
    from unittest.mock import AsyncMock, MagicMock
    from services.message_service import MessageService

    db = MagicMock()
    service = MessageService(db)
    service.conversation_service.get_conversation = AsyncMock()
    rows = db.table().select().eq().ilike().order().range().execute()
    rows.data = [message([step(business_facts={"restricted": True})]),
                 message([{"type": "text", "text": "private-output"}])]
    result = await service.search_messages("c", "u", "private-output")
    assert result["total"] == 1
    assert result["messages"][0]["content"] == rows.data[1]["content"]


@pytest.mark.parametrize("dispatch", ["started", "cached", "replayed"])
@pytest.mark.parametrize("business, public", [("error", "工具执行失败"), ("timeout", "工具执行超时")])
@pytest.mark.parametrize("status", ["completed", "error"])
def test_receipt_controls_public_failure_text(dispatch, business, public, status):
    diagnostic = "Traceback /private/data/users.csv: ERP upstream 500, request_id=private"
    block = step(status=status, output=diagnostic,
                 business_facts=dict(dispatch=dispatch, business_status=business, coverage="unknown"))
    event = {"event_type": "content_block_add", "payload": {"block": block}}
    history = format_message(message([block]))["content"][0]
    live = build_content_block_add("t", "c", "m", block)["payload"]["block"]
    replay = build_subscribed("t", accumulated_blocks=[block], events=[event])["payload"]
    for published in (history, live, replay["accumulated_blocks"][0], replay["events"][0]["payload"]["block"]):
        assert published["output"] == public
        assert "private" not in str(published)
    assert block["output"] == diagnostic
