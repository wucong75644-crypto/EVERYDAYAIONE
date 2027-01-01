"""Native documentation links in synthetic prompts, with isolated Redis and mock HTTP."""
import pytest

from services.desktop_kie_prefix import snapshot
from services.desktop_kie_messages import build_payload
from tests.test_desktop_compaction_independent import _history, _append, _compress, _turn
from tests.test_desktop_kie_provider import HAIKU, SONNET, wire  # noqa: F401
from tests.test_xl_cache_policy import isolated  # noqa: F401

SOURCE = "https://github.com/openclaw/openclaw"
COMMUNITY = "https://community.openclaw.ai/"
NATIVE = (
    "You are a personal assistant running inside OpenClaw.\n"
    "## Documentation\nMirror: https://docs.openclaw.ai\n"
    f"Source: {SOURCE}\nCommunity: {COMMUNITY}\n"
    "## Tooling\n" + "Keep the tool call paired with its result. " * 260
)


@pytest.mark.parametrize("model", [HAIKU, SONNET])
@pytest.mark.parametrize("turns", [100, 200])
async def test_native_system_compacts_and_recovers(isolated, wire, model, turns):
    args = _history()
    args["messages"][0]["content"] = NATIVE
    for turn in range(turns):
        age = turn % 40
        if turn and not age:
            _compress(args, turn, to_system=turn % 80 == 0)
        plan, info = await _turn(
            wire, args, model, mark=age >= 2, read=5200 if age > 2 else 0,
            write=5200 if age == 2 else 128 if age > 2 else 0,
        )
        assert plan is not None and plan.ticket.feedback == "continue", info
        if turn and not age:
            assert info["change"] == "changed"
        if age >= 2:
            assert plan.ticket.target.kind == "tool_result"
        _append(args, turn)
    state = await isolated.hgetall(plan.ticket.key)
    assert "pause" not in state and "owner" not in state
    assert not any(value in str(state) for value in (SOURCE, COMMUNITY, "Parcel"))


@pytest.mark.parametrize("link", [SOURCE, COMMUNITY])
def test_native_link_is_hashed_as_written(link):
    args = _history()
    baseline = snapshot(build_payload(HAIKU, args))
    args["messages"][0]["content"] += "\n" + link
    points = snapshot(build_payload(HAIKU, args))
    assert points and points[0].digest != baseline[0].digest


@pytest.mark.parametrize("extra", [
    SOURCE + "?ref=main", SOURCE + "#readme", SOURCE + "/issues", SOURCE + ".git",
    COMMUNITY + "?q=topic", COMMUNITY + "topic", "https://community.openclaw.ai.example.invalid/",
    "https://example.invalid/", "https://docs.openclaw.ai/topic?x=1",
    "request_id=synthetic", "timestamp: now", "token=synthetic", "data:image/png;base64,AA==",
])
def test_native_block_still_inspected(extra):
    args = _history()
    args["messages"][0]["content"] = NATIVE + "\n" + extra
    assert snapshot(build_payload(SONNET, args)) == []


@pytest.mark.parametrize("link", [SOURCE, COMMUNITY])
@pytest.mark.parametrize("location", ["user", "assistant", "tool_use", "tool_result", "schema"])
def test_fixed_links_do_not_extend_non_system_prefix(link, location):
    args = _history()
    _append(args, 0)
    payload = build_payload(HAIKU, args)
    baseline = snapshot(payload)
    assert [p.kind for p in baseline] == ["system", "text", "tool_use", "tool_result"]
    if location == "schema":
        payload["tools"][0]["description"] = link
        expected = []
    elif location == "user":
        payload["messages"][0]["content"][0]["text"] = link
        expected = baseline[:1]
    elif location == "assistant":
        payload["messages"][1]["content"].insert(0, dict(type="text", text=link))
        expected = baseline[:2]
    elif location == "tool_use":
        payload["messages"][1]["content"][0]["input"] = {"value": link}
        expected = baseline[:2]
    else:
        payload["messages"][2]["content"][0]["content"] = link
        expected = baseline[:3]
    assert snapshot(payload) == expected
