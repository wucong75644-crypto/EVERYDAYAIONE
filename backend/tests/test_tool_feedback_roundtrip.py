"""Public feedback must reach both model projections without leaking raw diagnostics."""
import json
from types import SimpleNamespace

from services.agent.agent_result import AgentResult
from services.agent.observability.model_request import (
    capture_requests, checkpoint_requests, record_request, record_response,
)
from services.sandbox.executor import _append_emit_hints
from tests.test_tool_result_persistence_06 import envelope


def test_recovery_hints_are_bounded_and_do_not_grant_retries():
    raw = AgentResult("解析失败", status="error", metadata={
        "suggested_action": "ask_user", "debug_details": "private",
    })
    result, _ = envelope(raw)
    for consumer in ("chat", "tool_loop"):
        content = str(result.model_content(consumer))
        assert "ask_user" in content and "private" not in content
    raw.metadata["suggested_action"] = "retry_immediately"
    assert "check_state" in str(result.model_content("chat"))
    assert "无法核实" in str(result.model_content("tool_loop"))
    raw.metadata["suggested_action"] = "private"
    assert "private" not in str(result.model_content("chat"))


def test_delivery_summary_separates_calculation_from_download():
    meta = {}
    result = _append_emit_hints("ok", [
        dict(kind="file", url="https://example.invalid/result"),
        dict(kind="image", workspace_path="output/a.png"),
        dict(kind="file")], delivery=meta)
    assert meta["file_delivery"] == dict(url_returned=1, workspace_only=1, unconfirmed=1)
    assert "unconfirmed=1" in result and "重复运行" in result


def test_serialized_tool_feedback_links_to_response_across_protocols():
    state = {}
    runtime = SimpleNamespace(checkpoint_base=state)
    record_response(runtime, 0, 'tool_calls', [dict(id='private-id', name='test', arguments='{}')])
    with capture_requests(rows := []):
        record_request({'messages': [dict(role='tool', tool_call_id='private-id', content='private-error')]}, 'chat')
        record_request({'input': [dict(type='function_call_output', call_id='private-id', output='private-error')]}, 'responses')
    checkpoint_requests(state, rows, 1, None, None)
    a, b = state['_model_wire_history_v1']
    assert a['tool_feedback'] == b['tool_feedback']
    assert a['tool_feedback'][0]['call_sha256'] == state['_model_responses_v1'][0]['calls'][0]['call_sha256']
    assert 'private' not in json.dumps(state)


def test_actor_identity_after_dashscope_conversion():
    from services.adapters.dashscope.responses import chat_messages, response_input
    for key in ('actor-call:' + 'x' * 86, 'wcid_reserved', '非英文'):
        messages = [dict(role='tool', tool_call_id=key, content='error')]
        state = {}
        record_response(SimpleNamespace(checkpoint_base=state), 0, 'tool_calls',
                        [dict(id=key, name='test', arguments='{}')])
        with capture_requests(rows := []):
            record_request({'messages': chat_messages(messages, cache=False)}, 'chat')
            record_request({'input': response_input(messages, 'qwen')}, 'responses')
        expected = state['_model_responses_v1'][0]['calls'][0]['wire_call_sha256']
        assert len(rows) == 2
        assert all(row['tool_feedback'][0]['call_sha256'] == expected for row in rows)
