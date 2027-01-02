"""Claude schema names versus values. Local Redis and synthetic KIE only."""
import json
from copy import deepcopy
from hashlib import sha256

import pytest

from services.desktop_kie_messages import build_payload
from services.desktop_kie_prefix import snapshot
from tests import test_desktop_compaction_independent as replay
from tests.test_desktop_kie_provider import HAIKU, SONNET, wire  # noqa: F401
from tests.test_xl_cache_policy import isolated  # noqa: F401


NAMES = ("token", "cookie", "password", "base64")


def _schema(names=NAMES):
    return dict(type="object", properties={k: {"type": "string"} for k in names},
                required=list(names))


def _args(names=NAMES):
    args = deepcopy(replay._history())
    args["tools"][0]["function"]["parameters"] = _schema(names)
    return args


@pytest.mark.parametrize("name", NAMES)
def test_original_schema_hash(name):
    payload = build_payload(HAIKU, _args([name]))
    before = deepcopy(payload)
    points = snapshot(payload)
    assert points and payload == before

    def raw(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()

    digest = sha256(raw(["claude-prefix-v1", HAIKU, payload["tools"], payload.get("tool_choice")]))
    digest.update(raw(["system", -1, 0, payload["system"][0]]))
    assert points[0].digest == digest.hexdigest()


DESCRIPTIONS = {
    "media": "Media URL/path. data: use buffer.",
    "buffer": "Base64 attachment payload; data URL ok.",
}


def _native():
    args = _args()
    schema = args["tools"][0]["function"]["parameters"]
    native = _schema((*NAMES, "gatewayToken", "pageToken"))
    message = dict(type="object", properties={
        key: dict(type="string", description=text) for key, text in DESCRIPTIONS.items()
    })
    args["tools"].append(dict(type="function", function=dict(name="message", parameters=message)))
    schema.update(properties={"n": {"type": "integer"}, "options": native}, required=["n"])
    return args


@pytest.mark.parametrize("field", DESCRIPTIONS)
@pytest.mark.parametrize("change", ["suffix", "case", "swap", "wrong_location", "other_tool", "nested"])
def test_descriptions_are_context_specific(field, change):
    args = _native()
    fn = args["tools"][1]["function"]
    attrs = fn["parameters"]["properties"]
    value = DESCRIPTIONS[field]
    if change == "suffix":
        attrs[field]["description"] += " Extra."
    elif change == "case":
        attrs[field]["description"] = value.swapcase()
    elif change == "swap":
        attrs[field]["description"] = DESCRIPTIONS["buffer" if field == "media" else "media"]
    elif change == "other_tool":
        fn["name"] = "unrelated"
    elif change == "nested":
        fn["parameters"] = dict(type="object", properties={"wrapped": fn["parameters"]})
    else:
        fn["description"] = value
    assert snapshot(build_payload(SONNET, args)) == []


@pytest.mark.parametrize("keyword", ["default", "examples", "const", "enum"])
@pytest.mark.parametrize("name", [*NAMES, "gatewayToken", "pageToken"])
def test_values_not_declarations(keyword, name):
    args = _native()
    prop = args["tools"][0]["function"]["parameters"]["properties"]["options"]["properties"][name]
    prop[keyword] = ["synthetic"] if keyword in ("examples", "enum") else "synthetic"
    assert snapshot(build_payload(HAIKU, args)) == []


@pytest.mark.parametrize("name", [*NAMES, "gatewayToken", "pageToken"])
@pytest.mark.parametrize("role", ["description", "tool_use", "tool_result"])
def test_real_data_stops_before_unsafe_block(name, role):
    args = _native()
    replay._append(args, 0)
    args = deepcopy(args)
    tool, result = args["messages"][-2:]
    value = json.dumps({name: "synthetic"})
    if role == "description":
        args["tools"][0]["function"]["description"] = value
        expected = []
    elif role == "tool_use":
        tool["tool_calls"][0]["function"]["arguments"] = value
        expected = ["system", "text"]
    else:
        result["content"] = value
        expected = ["system", "text", "tool_use"]
    info = {}
    points = snapshot(build_payload(SONNET, args), info)
    assert [p.kind for p in points] == expected
    assert "synthetic" not in str(info)


@pytest.mark.parametrize("model", [HAIKU, SONNET])
@pytest.mark.parametrize("rounds", [100, 200])
async def test_long_schema_isolation(isolated, wire, monkeypatch, model, rounds):
    args = _native()
    first = replay.BRANCH
    second = "distinct_schema_branch"
    for turn in range(rounds):
        plan, info = await replay._turn(
            wire, args, model, mark=turn >= 2, read=5200 + 128 * (turn - 3) if turn > 2 else 0,
            write=5200 if turn == 2 else 128 if turn > 2 else 0,
        )
        assert plan is not None and plan.ticket.feedback == "continue", info
        if turn >= 2:
            assert plan.ticket.target.kind == "tool_result"
        if turn == 5:
            monkeypatch.setattr(replay, "BRANCH", second)
            other, _ = await replay._turn(wire, args, model, mark=False)
            assert other is not None and other.ticket.key != plan.ticket.key
            monkeypatch.setattr(replay, "BRANCH", first)
        replay._append(args, turn)
    state = await isolated.hgetall(plan.ticket.key)
    assert not {"owner", "pause"} & state.keys()
    assert not any(value in str(state) for value in ("gatewayToken", "Parcel", first, second))


def _extensions():
    args = _native()
    props = {"requestId": {"type": "string"}}
    nodes = dict(name="nodes", parameters=dict(type="object", properties=props))
    encoding = dict(type="string", enum=["utf8", "base64"])
    items = dict(type="object", properties={"encoding": encoding})
    params = dict(type="object", properties={"attachments": dict(type="array", items=items)})
    spawn = dict(name="sessions_spawn", parameters=params)
    args["tools"].extend(dict(type="function", function=f) for f in [nodes, spawn])
    return args, nodes, spawn, encoding


def test_native_nodes_and_spawn():
    args, *_ = _extensions()
    payload = build_payload(HAIKU, args)
    before = deepcopy(payload)
    assert len(snapshot(payload)) == 2
    assert payload == before


@pytest.mark.parametrize("change", [
    "actual_time", "actual_value", "misnamed_nodes", "misnamed_spawn", "extra_encoding",
    "reversed_order", "outside_attachments", "embedded_clock", "request_default",
])
def test_nodes_and_spawn_not_global(change):
    args, nodes, spawn, encoding = _extensions()
    if change == "actual_time":
        nodes["description"] = "2030-01-01T00:00:00Z"
    elif change == "embedded_clock":
        nodes["description"] = "timestamp"
    elif change == "actual_value":
        encoding["default"] = "base64"
    elif change == "misnamed_nodes":
        nodes["name"] += "_other"
    elif change == "misnamed_spawn":
        spawn["name"] += "_other"
    elif change == "reversed_order":
        encoding["enum"].reverse()
    elif change == "extra_encoding":
        encoding["enum"].append("hex")
    elif change == "outside_attachments":
        spawn["parameters"]["properties"]["encoding"] = encoding
    else:
        nodes["parameters"]["properties"]["requestId"]["default"] = "example"
    assert not snapshot(build_payload(HAIKU, args))
