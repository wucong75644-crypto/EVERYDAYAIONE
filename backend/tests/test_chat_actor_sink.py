"""ActorWebSink 单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services.handlers.chat.actor_sink import (
    ActorDelivery,
    ActorWebSink,
)


class _RPC:
    def __init__(self, result):
        self._result = result

    async def execute(self):
        return SimpleNamespace(data=self._result)


class _DB:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        outcome = self.outcomes.pop(0) if self.outcomes else {"outcome": "updated"}
        return _RPC(outcome)


class _AlwaysUnavailableDB:
    def rpc(self, _name, _params):
        return _RPC(None)


class _WebSocket:
    def __init__(self):
        self.messages = []

    async def send_to_task_or_user(self, task_id, user_id, message, org_id=None):
        self.messages.append((task_id, user_id, org_id, message))


class _FailingWebSocket:
    async def send_to_task_or_user(self, *_args, **_kwargs):
        raise ConnectionError("redis down")


class _DeliveryStore:
    def __init__(self, failures: int = 0):
        self.events = []
        self.event_ids = []
        self.snapshots = []
        self._seq = 0
        self._failures = failures

    async def begin(self, **_kwargs):
        from services.conversation_delivery_store import DeliverySession

        return DeliverySession(
            session_id="session-1",
            stream_id="stream-1",
            execution_attempt=2,
            next_seq=self._seq,
            snapshot_seq=0,
            snapshot_content="",
            snapshot_blocks=[],
        )

    async def append(self, *, event_type, payload, event_id, **_kwargs):
        self.event_ids.append(event_id)
        if self._failures:
            self._failures -= 1
            raise ConnectionError("delivery rpc timeout")
        self._seq += 1
        self.events.append((event_type, payload))
        return {"outcome": "appended", "delivery_seq": self._seq}

    async def save_snapshot(self, *, content, blocks, **_kwargs):
        self.snapshots.append((content, blocks))
        return {"outcome": "saved"}


def _delivery() -> ActorDelivery:
    return ActorDelivery(
        task_id="internal-1",
        push_task_id="client-1",
        execution_token="token-1",
        conversation_id="conv-1",
        message_id="message-1",
        user_id="user-1",
        org_id="org-1",
        model_id="model-1",
    )


@pytest.mark.asyncio
async def test_sink_streams_and_persists_with_execution_token():
    db = _DB([{"outcome": "updated"}, {"outcome": "updated"}])
    websocket = _WebSocket()
    sink = ActorWebSink(db, _delivery(), asyncio.Event(), websocket)

    await sink.start()
    await sink.on_text("你好")
    block = {"type": "text", "text": "你好"}
    await sink.on_block(block)
    await sink.flush()

    assert [item[3]["type"] for item in websocket.messages] == [
        "message_start",
        "message_chunk",
        "content_block_add",
        "stream_end",
    ]
    assert db.calls[-1][1]["p_execution_token"] == "token-1"
    assert db.calls[-1][1]["p_accumulated_content"] == "你好"
    assert db.calls[-1][1]["p_accumulated_blocks"].obj == [block]


@pytest.mark.asyncio
async def test_sink_cancels_execution_when_progress_fencing_is_lost():
    event = asyncio.Event()
    sink = ActorWebSink(
        _DB([{"outcome": "ownership_lost"}]),
        _delivery(),
        event,
        _WebSocket(),
    )

    with pytest.raises(asyncio.CancelledError):
        await sink.on_block({"type": "text", "text": "partial"})

    assert event.is_set()


@pytest.mark.asyncio
async def test_sink_degrades_when_progress_store_is_temporarily_unavailable():
    db = _DB([None])
    websocket = _WebSocket()
    sink = ActorWebSink(db, _delivery(), asyncio.Event(), websocket)

    await sink.on_block({"type": "text", "text": "partial"})

    assert websocket.messages[0][3]["type"] == "content_block_add"


@pytest.mark.asyncio
async def test_sink_requires_progress_persistence_at_pause_safe_point():
    sink = ActorWebSink(
        _AlwaysUnavailableDB(), _delivery(), asyncio.Event(), _WebSocket(),
    )

    await sink.on_block({"type": "text", "text": "partial"})

    with pytest.raises(RuntimeError, match="ACTOR_PROGRESS_PERSIST_REQUIRED"):
        await sink.flush_progress()


@pytest.mark.asyncio
async def test_sink_delivery_failure_does_not_abort_generation():
    sink = ActorWebSink(
        _DB([{"outcome": "updated"}]),
        _delivery(),
        asyncio.Event(),
        _FailingWebSocket(),
    )

    await sink.start()
    await sink.on_text("继续生成")


@pytest.mark.asyncio
async def test_sink_block_update_is_ordered_and_persisted():
    db = _DB([{"outcome": "updated"}] * 8)
    websocket = _WebSocket()
    delivery_store = _DeliveryStore()
    sink = ActorWebSink(
        db, _delivery(), asyncio.Event(), websocket,
        delivery_store=delivery_store,
    )

    running = {
        "type": "tool_step",
        "tool_name": "erp_agent",
        "tool_call_id": "call-1",
        "status": "running",
    }
    completed = {**running, "status": "completed", "output": "查询完成"}

    await sink.start()
    await sink.on_block(running)
    await sink.on_block_update(completed)

    assert [event[0] for event in delivery_store.events] == [
        "message_start", "content_block_add", "content_block_add",
    ]
    assert websocket.messages[-1][3]["payload"]["block"]["status"] == "completed"
    assert websocket.messages[-1][3]["payload"]["delivery_seq"] == 3
    assert delivery_store.snapshots[-1][1] == [completed]


@pytest.mark.asyncio
async def test_sink_retries_delivery_persistence_with_the_same_event_id():
    websocket = _WebSocket()
    delivery_store = _DeliveryStore(failures=2)
    sink = ActorWebSink(
        _DB([]), _delivery(), asyncio.Event(), websocket,
        delivery_store=delivery_store,
    )

    await sink.start()

    assert len(delivery_store.event_ids) == 3
    assert len(set(delivery_store.event_ids)) == 1
    assert [item[3]["type"] for item in websocket.messages] == ["message_start"]


@pytest.mark.asyncio
async def test_sink_stops_when_delivery_persistence_retries_are_exhausted():
    websocket = _WebSocket()
    delivery_store = _DeliveryStore(failures=3)
    sink = ActorWebSink(
        _DB([]), _delivery(), asyncio.Event(), websocket,
        delivery_store=delivery_store,
    )

    with pytest.raises(RuntimeError, match="DELIVERY_EVENT_PERSISTENCE_FAILED"):
        await sink.start()

    assert len(delivery_store.event_ids) == 3
    assert websocket.messages == []

@pytest.mark.asyncio
async def test_prompt_stream_updates_one_block_and_snapshot_through_final_promotion():
    import json
    from pathlib import Path
    from services.handlers.chat.outcome_builder import build_content_parts
    wire=json.loads((Path(__file__).parent/'fixtures/prompt_streaming_wire.json').read_text())
    db,ws,store=_DB([]),_WebSocket(),_DeliveryStore()
    sink=ActorWebSink(db,_delivery(),asyncio.Event(),ws,store)
    await sink.start()
    for block in wire['blocks']:
        await sink.on_block(block)
    assert sink._text==wire['text'] and sink._blocks==[wire['blocks'][-1]]
    assert store.snapshots[-1]==(wire['text'],[wire['blocks'][-1]])
    delivered=[payload['block'] for kind,payload in store.events if kind=='content_block_add']
    assert delivered==wire['blocks']
    assert all(b['content_incomplete'] and not b.get('content_artifact_id') for b in delivered[:-1])
    assert build_content_parts(sink._blocks,fallback_text=sink._text)[0].content_delivery_id==wire['blocks'][-1]['content_delivery_id']

@pytest.mark.asyncio
async def test_restored_preview_rebuilds_its_text_offset_before_final_promotion():
    sink=ActorWebSink(_DB([]),_delivery(),asyncio.Event(),_WebSocket(),_DeliveryStore())
    draft={'type':'text','text':'原稿','content_delivery_id':'delivery','content_incomplete':True}
    await sink.on_block(draft)
    repair = {'type': 'tool_step', 'tool_name': 'generate_image', 'tool_call_id': 'invalid',
              'status': 'error', 'internal_image_repair': True}
    sink.seed_progress('前言原稿',[{'type':'text','text':'前言'},draft,repair])
    final={**draft,'text':'完整正文','content_artifact_id':'saved','content_incomplete':False}
    await sink.on_block(final)
    assert sink._text=='前言完整正文'
    assert sink._blocks==[{'type':'text','text':'前言'},final]


async def test_content_deltas_use_durable_text_channel_and_commit_never_republishes_body():
    from services.handlers.chat.content_stream import saved_status
    db, websocket, store = _DB([]), _WebSocket(), _DeliveryStore()
    sink = ActorWebSink(db, _delivery(), asyncio.Event(), websocket, delivery_store=store)
    await sink.start()
    body = '# 第一方案😀\n\n## 光线\n\n柔光。\n\n# 第二方案\n\n夜景。'
    offset = 0
    for chunk in (body[:9], body[9:23], body[23:]):
        await sink.on_block({'type': 'content_text_delta', 'content_delivery_id': 'body-1',
                             'content_offset': offset, 'chunk': chunk})
        offset += len(chunk.encode('utf-8'))
    before = sink._blocks[0]['text']
    saved = {'type': 'text', 'text': body, 'content_delivery_id': 'body-1',
             'content_artifact_id': 'saved-1', 'content_incomplete': False, 'content_append_only': True}
    await sink.on_block(saved_status(saved))
    await sink.flush_progress()
    wire = [message[3] for message in websocket.messages]
    assert ''.join(m['payload']['chunk'] for m in wire if m['type'] == 'message_chunk') == body
    status, = [m['payload']['block'] for m in wire if m['type'] == 'content_block_add']
    assert status['type'] == 'content_delivery_status' and 'text' not in status
    assert sink._text == before == body and sink._blocks == [saved]
    assert [kind for kind, _ in store.events] == ['message_start', *['message_chunk'] * 3, 'content_block_add']
    assert store.snapshots[-1] == (body, [saved])


@pytest.mark.asyncio
async def test_progress_seed_omits_private_evidence_and_keeps_the_step():
    sink = ActorWebSink(_DB([]), _delivery(), asyncio.Event(), _WebSocket(), _DeliveryStore())
    step = dict(type="tool_step", tool_name="file_search", tool_call_id="id", status="completed", output="可见项")
    internal = dict(step, _workspace_sources={"list": ["internal"]}, _workspace_requires_boundary=True)
    sink.seed_progress("", [internal])
    assert sink._blocks == [step]
    assert internal["_workspace_sources"] == {"list": ["internal"]}


@pytest.mark.asyncio
async def test_step_delivery_preserves_distinct_receipts_and_never_reopens_restricted_call():
    store, ws = _DeliveryStore(), _WebSocket()
    sink = ActorWebSink(_DB([]), _delivery(), asyncio.Event(), ws, store)
    await sink.start()
    preview = dict(type="tool_step", tool_name="read", tool_call_id="id", status="running")
    first = dict(preview, status="completed", output="first", business_facts={"source_ref": "a" * 32})
    second = dict(first, output="second", business_facts={"source_ref": "b" * 32})
    other = dict(first, tool_name="other", output="independent")
    await sink.on_block(preview)
    await sink.on_block_update(first)
    await sink.on_block_update(other)
    await sink.on_block_update(second)
    revised = dict(first, output="revised")
    await sink.on_block_update(revised)
    assert store.snapshots[-1][1] == [revised, other, second]
    before = len(store.events)
    await sink.on_block_update(preview)
    await sink.on_block(dict(preview, business_facts=first["business_facts"]))
    await sink.on_block_update(dict(first, status="unknown"))
    assert len(store.events) == before == len(ws.messages)

    await sink.on_block_update(dict(second, business_facts={"restricted": True}))
    narrow, independent = store.snapshots[-1][1]
    assert narrow["business_facts"]["restricted"] and "output" not in narrow
    assert independent == other
    assert store.events[-1][1]["block"] == ws.messages[-1][3]["payload"]["block"] == narrow
    await sink.on_block_update(second)
    await sink.on_block(revised)
    assert len(store.events) == before + 1 == len(ws.messages)
    assert store.snapshots[-1][1] == [narrow, other]


@pytest.mark.asyncio
async def test_resume_uses_same_step_merge_before_late_delivery():
    store, ws = _DeliveryStore(), _WebSocket()
    sink = ActorWebSink(_DB([]), _delivery(), asyncio.Event(), ws, store)
    await sink.start()
    pending = dict(type="tool_step", tool_name="read", tool_call_id="id", status="running")
    started = dict(pending, execution_status="not_started")
    final = dict(pending, status="completed", output="value", business_facts={"source_ref": "a" * 32})
    sink.seed_progress("", [started, pending, final, pending])
    assert sink._blocks == [final]
    await sink.on_block_update(started)
    assert sink._blocks == [final] and len(store.events) == 1
    sink.seed_progress("", [pending])
    await sink.on_block_update(started)
    assert sink._blocks == [pending] and len(store.events) == 1
