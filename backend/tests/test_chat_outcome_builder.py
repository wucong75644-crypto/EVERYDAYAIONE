"""Chat 内容块结果构造测试。"""

from schemas.message import (
    ChartPart,
    DiagramPart,
    FilePart,
    FormPart,
    ImagePart,
    InterruptMarkerPart,
    TablePart,
    TextPart,
    ThinkingPart,
    ToolResultPart,
    ToolStepPart,
)
from services.handlers.chat.outcome_builder import (
    append_final_turn_blocks,
    build_content_parts,
)


def test_build_content_parts_preserves_mixed_block_order() -> None:
    blocks = [
        {"type": "thinking", "text": "分析", "duration_ms": 12},
        {"type": "text", "text": "结果"},
        {
            "type": "tool_step",
            "tool_name": "query",
            "tool_call_id": "call-1",
            "status": "completed",
            "input": "{}",
            "output": "ok",
        },
        {"type": "tool_result", "tool_name": "query", "text": "ok"},
        {"type": "image", "url": "https://cdn.test/image.png", "alt": "image"},
        {
            "type": "file",
            "url": "https://cdn.test/report.csv",
            "name": "report.csv",
            "mime_type": "text/csv",
        },
        {"type": "chart", "option": {"series": []}, "title": "趋势"},
        {
            "type": "diagram",
            "format": "mermaid",
            "source": "flowchart TD\nA-->B",
            "title": "流程",
        },
        {
            "type": "form",
            "form_id": "form-1",
            "form_type": "confirmation",
            "title": "确认",
            "fields": [],
        },
        {
            "type": "table",
            "title": "统计",
            "columns": ["有效订单数", "有效金额"],
            "rows": [{"有效订单数": 128, "有效金额": 2260.5}],
        },
        {
            "type": "interrupt_marker",
            "interrupted_at": "2026-09-06T00:00:00Z",
            "reason": "user_cancel",
        },
    ]

    parts = build_content_parts(blocks, fallback_text="unused")

    assert [type(part) for part in parts] == [
        ThinkingPart,
        TextPart,
        ToolStepPart,
        ToolResultPart,
        ImagePart,
        FilePart,
        ChartPart,
        DiagramPart,
        FormPart,
        TablePart,
        InterruptMarkerPart,
    ]


def test_build_content_parts_keeps_plain_media_markers_as_text() -> None:
    text = (
        '{"image":"https://example.test/a.jpg"} '
        "[FILE]https://example.test/a.csv|a.csv|text/csv|1[/FILE]"
    )

    parts = build_content_parts([], fallback_text=text)

    assert parts == [TextPart(text=text)]


def test_build_content_parts_inserts_fallback_thinking_before_text() -> None:
    parts = build_content_parts(
        [],
        fallback_text="答案",
        fallback_thinking="思考",
        fallback_thinking_duration_ms=25,
    )

    assert isinstance(parts[0], ThinkingPart)
    assert parts[0].duration_ms == 25
    assert parts[1] == TextPart(text="答案")


def test_append_final_turn_blocks_respects_thinking_commit_state() -> None:
    blocks: list[dict] = []

    append_final_turn_blocks(
        blocks,
        thinking="推理",
        thinking_committed=False,
        thinking_duration_ms=18,
        text="结论",
    )
    append_final_turn_blocks(
        blocks,
        thinking="已经提交",
        thinking_committed=True,
        thinking_duration_ms=30,
        text="",
    )

    assert blocks == [
        {"type": "thinking", "text": "推理", "duration_ms": 18},
        {"type": "text", "text": "结论"},
    ]


def test_unknown_content_block_is_ignored() -> None:
    parts = build_content_parts(
        [{"type": "future_block", "value": "x"}],
        fallback_text="unused",
    )

    assert parts == []


def test_submitted_form_keeps_change_reference_through_completion_and_api():
    from pydantic import TypeAdapter
    from schemas.message import ContentPart, serialize_content_parts
    parts = build_content_parts([{
        "type": "form", "form_type": "scheduled_task_create", "form_id": "form1",
        "status": "submitted", "change_set_id": "change1", "fields": [],
    }], fallback_text="")
    wire = serialize_content_parts(parts)
    assert wire[0]["change_set_id"] == "change1"
    assert TypeAdapter(list[ContentPart]).validate_python(wire)[0].change_set_id == "change1"


def test_skill_proposal_reference_survives_completion_and_api():
    from pydantic import TypeAdapter
    from schemas.message import ContentPart, SkillProposalPart, serialize_content_parts

    parts = build_content_parts([{
        "type": "skill_proposal",
        "proposal_id": "proposal-1",
        "title": "商品图风格拆解",
    }], fallback_text="")
    wire = serialize_content_parts(parts)

    assert parts == [SkillProposalPart(
        proposal_id="proposal-1",
        title="商品图风格拆解",
    )]
    assert wire == [{
        "type": "skill_proposal",
        "proposal_id": "proposal-1",
        "title": "商品图风格拆解",
    }]
    validated = TypeAdapter(list[ContentPart]).validate_python(wire)
    assert validated[0].proposal_id == "proposal-1"


def test_source_reads_stay_in_execution_records_and_out_of_visible_message():
    blocks = [{'type': 'tool_step', 'tool_name': 'get_conversation_context',
               'tool_call_id': 'read-source', 'status': 'completed', 'output': 'private source metadata'},
              {'type': 'text', 'text': '已准备所选内容'}]
    parts = build_content_parts(blocks, fallback_text="")
    assert [part.type for part in parts] == ['text']
    assert blocks[0]['tool_call_id'] == 'read-source'


def test_saved_planner_card_survives_final_message_conversion():
    from services.handlers.emit_payloads import build_block_from_payload

    card = build_block_from_payload(dict(kind='ecom_plan', plan_id='saved', revision=2, status='ready',
        images=[dict(item_id='item', position=1, name='主图', purpose='展示封面')]))
    parts = build_content_parts([card, dict(type='text', text='已更新')], fallback_text='')
    assert [part.type for part in parts] == ['ecom_plan', 'text']
    assert (parts[0].plan_id, parts[0].revision, parts[0].images) == ('saved', 2, card['images'])


async def test_same_ready_plan_reentry_publishes_once_and_preserves_other_versions():
    from types import SimpleNamespace
    from services.handlers.chat.execution_engine import _consume_emit_payloads
    from services.handlers.chat.execution_sink import CollectingExecutionSink

    blocks = []
    sink = CollectingExecutionSink()
    for revision in (1, 2, 2):
        handler = SimpleNamespace(_pending_emit_payloads=[
            dict(kind='ecom_plan', plan_id='saved', revision=revision, status='ready')])
        await _consume_emit_payloads(handler, blocks, sink)
    assert [b['revision'] for b in blocks] == [1, 2]
