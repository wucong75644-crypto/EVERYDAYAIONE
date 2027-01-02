"""Independent synthetic long tasks. No provider access, persistent DB or bill changes."""
import json
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.desktop_kie_cache import plan_cache
from services.desktop_kie_messages import build_payload
from services.desktop_kie_provider import stream_kie
from tests.test_desktop_chat import PATH, part, system  # noqa: F401
from tests.test_desktop_kie_provider import CALL, CLAUDE_REPLY, GPT, GPT_REPLY, HAIKU, SONNET, wire  # noqa: F401
from tests.test_xl_cache_policy import isolated  # noqa: F401


EMPLOYEE = SimpleNamespace(org_id="synthetic_org", user_id="synthetic_actor")


def _task(topic="blue"):
    tools = [
        dict(type="function", function=dict(
            name="inspect_order" if i == 0 else f"local_tool_{i}",
            description="Inspect local order details. " * 42,
            parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
        )) for i in range(17)
    ]
    # OpenClaw file-transfer schema excerpts. These are declarations only.
    for index, name, props in (
        (9, "file_write", {"contentBase64": {
            "type": "string", "description": "Base64-encoded bytes to write. Maximum 16 MB after decode.",
        }}),
        (10, "dir_list", {
            "pageToken": {
                "type": "string",
                "description": "Pagination token from a previous dir_list call. Omit to start from the beginning.",
            },
            "gatewayToken": {"type": "string"},
        }),
    ):
        tools[index]["function"] = dict(name=name, parameters=dict(type="object", properties=props))
    tools[11]["function"]["parameters"]["properties"]["apiKey"] = {"type": "string"}
    return dict(messages=[
        dict(role="system", content="https://docs.openclaw.ai/tools " + "Read only. " * 490),
        dict(role="user", content=f"Find the order in {topic}"),
    ], tools=tools, max_tokens=128)


def _grow(body, i):
    key = f"call_{i}"
    body["messages"].extend([
        dict(role="assistant", tool_calls=[dict(CALL, id=key)]),
        dict(role="tool", tool_call_id=key, content="row data " * 230 + f"end_{i}"),
    ])


def _step(body, i):
    if i:
        _grow(body, i)
    if i and i % 50 == 0:
        rows = body["messages"]
        rows[1:-2] = [dict(role="user", content=f"Compact report {i}")]


async def _send(wire, model, body, branch, read, write, *, employee=EMPLOYEE):
    order, info = str(uuid4()), {}
    plan = await plan_cache(model, body, employee, branch, order, diagnostic=info)
    p, w, r, o = (12, 15, 1, 60) if model == HAIKU else (160, 200, 8, 800)
    ordinary = 8000 + (len(body["messages"]) - 2) * 256 - read - write
    assert ordinary >= 0
    amount = Decimal(ordinary * p + write * w + read * r + 4 * o) / 1_000_000
    usage = dict(input_tokens=ordinary, output_tokens=4,
                 cache_read_input_tokens=read, cache_creation_input_tokens=write)
    sent = wire(dict(CLAUDE_REPLY, usage=usage, credits_consumed=str(amount)))
    chunks = [c async for c in stream_kie(model, "mock", dict(
        body, _kie_order=order, _kie_cache=plan, _kie_decision=info))]
    assert chunks[-1].credits_consumed == amount
    assert chunks[-1].prompt_tokens == read + write + ordinary
    [(_, payload)] = sent
    sent.clear()
    marks = []
    for i, blocks in enumerate([payload["system"], *(m["content"] for m in payload["messages"])]):
        for block in blocks:
            if "cache_control" in block:
                assert block.pop("cache_control") == {"type": "ephemeral"}
                marks.append((i, block["type"]))
    assert payload == build_payload(model, body)
    return marks, info


@pytest.mark.parametrize("turns", [100, 200])
@pytest.mark.parametrize("model", [HAIKU, SONNET])
async def test_kie_rolls_past_tool_schema_and_recovers(isolated, wire, model, turns):
    body = _task()
    for i in range(turns):
        _step(body, i)
        age = i % 50
        size = 8000 + (len(body["messages"]) - 2) * 256
        marks, info = await _send(
            wire, model, body, "a" * 64, size - 1024 if age > 2 else 0,
            size - 512 if age == 2 else 512 if age > 2 else 0,
        )
        expected = [(len(body["messages"]) - 3, "tool_result")] if age >= 2 else []
        assert marks == expected, (i, info)
        if i and age == 0:
            assert info["change"] == "changed"


@pytest.mark.parametrize("model", [HAIKU, SONNET])
async def test_different_branches_share_only_employee_base(isolated, wire, model):
    for branch in ("a", "b"):
        assert not (await _send(wire, model, _task(branch), branch * 64, 0, 0))[0]
    for org, user in [(EMPLOYEE.org_id, "other"), ("other", EMPLOYEE.user_id)]:
        actor = SimpleNamespace(org_id=org, user_id=user)
        assert not (await _send(wire, model, _task("c"), "c" * 64, 0, 0, employee=actor))[0]
    body = _task("b")
    for i, read, write in [(1, 0, 0), (2, 0, 7200), (3, 7200, 0)]:
        _grow(body, i)
        marks, info = await _send(wire, model, body, "b" * 64, read, write)
        assert marks == ([(0, "text")] if i >= 2 else []), info
    for org, user in [(EMPLOYEE.org_id, "other"), ("other", EMPLOYEE.user_id)]:
        actor = SimpleNamespace(org_id=org, user_id=user)
        assert not (await _send(wire, model, _task("d"), "d" * 64, 0, 0, employee=actor))[0]
    marks, info = await _send(wire, model, _task("c"), "c" * 64, 7200, 0)
    assert marks == [(0, "text")], info


@pytest.mark.parametrize("field", ["default", "const", "examples"])
@pytest.mark.parametrize("index,name", [(9, "contentBase64"), (10, "pageToken"), (11, "apiKey")])
async def test_actual_value_never_qualifies(isolated, wire, field, index, name):
    body = _task()
    key = body["tools"][index]["function"]["parameters"]["properties"][name]
    key[field] = ["private-marker"] if field == "examples" else "private-marker"
    for i in range(4):
        _step(body, i)
        marks, info = await _send(wire, HAIKU, body, "c" * 64, 0, 0)
        assert not marks and info["rejected_tool_index"] == index
        assert "private-marker" not in str(info)


@pytest.mark.parametrize("turns", [100, 200])
@pytest.mark.parametrize("alias,actual,prices", [
    ("xl-chat", "qwen4-35b-a3b", ("0.4", "0.02", "2.4")),
    ("qwen4-max", "qwen4-max", ("10", "0.5", "30")),
])
def test_qwen_automatic_sse_retains_tool_history(system, turns, alias, actual, prices):
    ordinary_rate, read_rate, output_rate = map(Decimal, prices)
    system.allowed = {actual}
    body = dict(_task(), model=alias, stream=True, stream_options={"include_usage": True})
    for i in range(turns):
        _step(body, i)
        total = 8000 + (len(body["messages"]) - 2) * 256
        usage = dict(prompt_tokens=total, completion_tokens=4, total_tokens=total + 4,
                     prompt_tokens_details={"cached_tokens": total - 512 if i % 50 else 0})
        system.events = [part(content="ok"), part("stop"), {"choices": [], "usage": usage}, "[DONE]"]
        res = system.client.post(PATH, json=body, headers={"Idempotency-Key": str(uuid4())})
        assert res.status_code == 200, (i, res.status_code)
        [sent] = system.posted
        system.posted.clear()
        assert sent["tools"] == body["tools"]
        assert sent["messages"] == body["messages"]
        assert not {"previous_response_id", "prompt_cache_key"} & sent.keys()
        assert "cache_control" not in json.dumps(sent)
        [receipt] = [json.loads(line[6:])["usage"] for line in res.text.splitlines()
                     if line.startswith("data: {") and '"usage"' in line]
        assert receipt == usage
        assert system.ledger.finish.call_count == i + 1
        # Synthetic Beijing list price. Validate the final decimal passed to the ledger.
        read = usage["prompt_tokens_details"]["cached_tokens"]
        cny_per_million = (total - read) * ordinary_rate + read * read_rate + 4 * output_rate
        expected = (cny_per_million / 35_000).quantize(Decimal("0.000001"))
        assert system.ledger.finish.call_args.args[1] == expected


@pytest.mark.parametrize("turns", [100, 200])
async def test_terra_keeps_automatic_mode_and_distinguishes_unknown(wire, turns):
    body = _task()
    prior = []
    for i in range(turns):
        _step(body, i)
        size = 8000 + (len(body["messages"]) - 2) * 256
        usage = dict(input_tokens=size, output_tokens=4)
        if i % 50:
            usage["input_tokens_details"] = {"cached_tokens": size - 512}
        sent = wire(dict(GPT_REPLY, usage=usage))
        chunks = [c async for c in stream_kie(GPT, "mock", body)]
        [(path, payload)] = sent
        sent.clear()
        assert path.endswith("/codex/v1/responses")
        assert not {"cache_control", "previous_response_id", "prompt_cache_key"} & payload.keys()
        assert len(payload["tools"]) == 17
        assert len(payload["input"]) == len(body["messages"])
        if i % 50:
            assert payload["input"][:-2] == prior
        if i:
            call, result = payload["input"][-2:]
            assert call["call_id"] == result["call_id"] == f"call_{i}"
            assert result["output"].endswith(f"end_{i}")
        prior = payload["input"]
        assert chunks[-1].prompt_tokens == size
        observed = (chunks[-1].prompt_tokens_details or {}).get("cached_tokens")
        assert observed == (size - 512 if i % 50 else None)
