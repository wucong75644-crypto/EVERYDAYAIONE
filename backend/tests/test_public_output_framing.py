"""Public framing depends on protocol boundaries, never on the meaning of text."""
import hashlib
import json

import pytest

from services.agent.observability.model_request import checkpoint_requests, record_turn_projection
from services.handlers.chat.public_output import OPEN, PublicOutput, enable


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_public_projection_is_invariant_to_chunk_splits(newline):
    text = '用户要求我分析以下代码：\n```\n' + OPEN + '\n```\n<span data-color="red">分析</span>'
    private = "abc " + OPEN + " suffix\n" + "x" * 18 + "\n"
    wire = private + OPEN + newline + text
    for i in range(len(wire) + 1):
        gate = PublicOutput()
        assert gate.feed(wire[:i]) + gate.feed(wire[i:]) == text
    gate = PublicOutput()
    assert ''.join(gate.feed(char) for char in wire) == text


def test_unframed_input_is_never_retained_or_replayed():
    gate = PublicOutput()
    assert gate.feed("a" * 100_000) == ""
    assert gate.feed(OPEN + "\n" + OPEN[:-1]) == ""
    assert not gate.opened
    source = [{"role": "user", "content": OPEN}]
    assert len(enable(source)) == 2
    assert len(source) == 1


def test_turn_summary_is_separate_from_attempts_and_never_saves_body():
    rows = [{}, {}]
    record_turn_projection(rows, "测试正文", True)
    checkpoint = {}
    checkpoint_requests(checkpoint, rows, 2, "disabled", None)
    first, last = checkpoint["_model_wire_history_v1"]
    assert first["turn_projection"] is None
    assert last["turn_projection"] == {
        "chars": 4, "has_calls": True,
        "sha256": hashlib.sha256("测试正文".encode()).hexdigest(),
    }
    assert "测试正文" not in json.dumps(checkpoint, ensure_ascii=False)
