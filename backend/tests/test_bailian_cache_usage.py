"""Synthetic supplier receipts only. No network or employee balance writes."""
import json
from decimal import Decimal
from unittest.mock import Mock

import httpx
import pytest

from services import model_cache_usage
from services.adapters.dashscope.chat_adapter import DashScopeChatAdapter
from services.adapters.dashscope.responses import ResponseStream, usage_fields
from services.adapters.types import StreamChunk
from tests.test_desktop_chat import PATH, QUESTION, USAGE, part, system  # noqa: F401


@pytest.mark.parametrize("value", [None, False, "0", -1, 1.25, 2**53])
def test_invalid_metrics_are_not_reported_as_zero(value):
    usage = dict(prompt_tokens=10, completion_tokens=3,
                 prompt_tokens_details=dict(cached_tokens=value, cache_creation_input_tokens=0),
                 completion_tokens_details=dict(reasoning_tokens=value))
    fields = usage_fields(usage, responses=False)
    assert fields["prompt_tokens_details"] == {"cache_creation_input_tokens": 0}
    assert fields["completion_tokens_details"] is None


@pytest.mark.parametrize("prompt,created,read", [(4801, 4793, 0), (4803, 0, 4736)])
def test_response_billing_steps_or_explicit_total_never_both(prompt, created, read):
    usage = dict(input_tokens=prompt, output_tokens=3,
                 input_tokens_details=dict(cached_tokens=read),
                 output_tokens_details=dict(reasoning_tokens=0),
                 x_details=[dict(prompt_tokens_details=dict(cache_creation_input_tokens=created))])
    result = usage_fields(usage, responses=True)
    assert result["prompt_tokens_details"] == dict(cached_tokens=read, cache_creation_input_tokens=created)
    assert result["completion_tokens_details"] == {"reasoning_tokens": 0}
    assert result["prompt_tokens"] == prompt
    usage["cache_creation_input_tokens"] = 0
    parser = ResponseStream("qwen3.8-flash")
    terminal = dict(type="response.completed", response=dict(usage=usage))
    [chunk] = parser.consume(terminal)
    assert chunk.prompt_tokens_details["cache_creation_input_tokens"] == 0
    assert not parser.consume(terminal)


@pytest.mark.parametrize("stream", [False, True])
def test_chat_details_are_allowlisted_and_cumulative_counts_not_summed(system, stream, monkeypatch):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    partial = dict(part(content="ok"), usage=dict(prompt_tokens=1, completion_tokens=1))
    receipt = dict(USAGE, prompt_tokens_details=dict(cached_tokens=0, cache_creation_input_tokens=17,
                                                  ignored="private"),
                   completion_tokens_details=dict(reasoning_tokens=4))
    system.events = [partial, part("stop"), {"usage": receipt}, "[DONE]"]
    body = dict(QUESTION, stream=stream)
    if stream:
        body.update(stream_options={"include_usage": True})
    result = system.client.post(PATH, json=body)
    assert result.status_code == 200 and "private" not in result.text
    if stream:
        [receipt] = [json.loads(line[6:])["usage"] for line in result.text.splitlines()
                     if line.startswith("data: {") and '"usage"' in line]
    else:
        receipt = result.json()["usage"]
    assert receipt == dict(USAGE, prompt_tokens_details=dict(cached_tokens=0, cache_creation_input_tokens=17),
                           completion_tokens_details=dict(reasoning_tokens=4))
    system.ledger.finish.assert_called_once()
    assert system.ledger.finish.call_args.args[-1] == dict(USAGE, cached_tokens=0,
        cache_creation_input_tokens=17, reasoning_tokens=4)
    assert len(system.posted) == 1
    log.info.assert_called_once()
    row = json.loads(log.info.call_args.args[1])
    assert row["cached_tokens"] == 0 and row["source"] == "desktop" and row["kie_credits"] is None


async def test_sync_details_and_zero_hit_logging(monkeypatch):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    receipt = dict(prompt_tokens=4771, completion_tokens=3, prompt_tokens_details=dict(
        cached_tokens=4746, cache_creation_input_tokens=17))
    adapter = DashScopeChatAdapter("fake", "qwen3.8-flash", session_cache_enabled=False)
    async with httpx.AsyncClient(base_url="https://invalid.example",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"usage": receipt}))) as client:
        adapter._client = client
        result = await adapter.chat_sync([{"role": "user", "content": "private"}])
    assert result.prompt_tokens_details == receipt["prompt_tokens_details"]
    log.info.assert_called_once()
    row = json.loads(log.info.call_args.args[1])
    assert row["uncached_tokens"] == 8 and row["reasoning_tokens"] is None
    assert "private" not in str(row)


def test_kie_amount_keeps_its_own_units_without_guessing_missing_tokens(monkeypatch):
    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    model_cache_usage.record_usage("gpt-6-1-terra", "kie.responses", StreamChunk(
        prompt_tokens=5760, prompt_tokens_details={"cached_tokens": 5632}, completion_tokens=1),
        desktop=True, kie_credits=Decimal("0.03"))
    row = json.loads(log.info.call_args.args[1])
    assert row["kie_credits"] == "0.03" and row["prompt_tokens"] == 5760
    assert row["cache_creation_input_tokens"] is None and row["uncached_tokens"] is None


def test_telemetry_uses_only_static_labels_and_never_interrupts_settlement(monkeypatch):
    from types import SimpleNamespace
    from services import model_gateway
    from services.adapters import factory

    log = Mock()
    monkeypatch.setattr(model_cache_usage, "logger", log)
    model = "qwen3.8-flash"
    ctx = SimpleNamespace(model_id=model, task_id="never_logged", turn_index=1, usage_kind="private")
    monkeypatch.setattr(model_gateway, "get_model_attempt_context", lambda: ctx)
    monkeypatch.setattr(model_gateway, "USAGE_KINDS", frozenset({"auto_title"}), raising=False)

    def emit(desktop=False):
        model_cache_usage.record_usage(model, "dashscope.chat_completions", StreamChunk(prompt_tokens=10),
                                       desktop=desktop)

    emit()
    assert json.loads(log.info.call_args.args[1])["task_kind"] == "tool_loop"
    assert "private" not in str(log.info.call_args) and "never_logged" not in str(log.info.call_args)
    ctx.usage_kind = "auto_title"
    emit()
    assert json.loads(log.info.call_args.args[1])["task_kind"] == "auto_title"
    emit(desktop=True)
    assert json.loads(log.info.call_args.args[1])["task_kind"] == "desktop_chat"
    monkeypatch.setattr(factory, "get_model_config", Mock(side_effect=ValueError("private")))
    emit()
    assert log.info.call_count == 3


@pytest.mark.parametrize('with_stop', [True, False])
def test_partial_cumulative_receipt_never_settles(system, with_stop):
    partial = part(None, content='partial')
    partial['usage'] = {'prompt_tokens': 100, 'completion_tokens': 1}
    system.events = [partial, part(None, content='more')]
    if with_stop:
        system.events.append(part('stop'))
    system.events.append('[DONE]')
    assert system.client.post(PATH, json=QUESTION).status_code == 502
    system.ledger.finish.assert_not_called()
    system.ledger.uncertain.assert_called_once()
    assert len(system.posted) == 1


@pytest.mark.parametrize("missing", ["prompt_tokens", "completion_tokens"])
def test_missing_terminal_total_goes_to_reconciliation(system, missing):
    usage = {k:v for k,v in USAGE.items() if k != missing}
    system.events = [part('stop', content='ok'), {'usage':usage}, '[DONE]']
    assert system.client.post(PATH,json=QUESTION).status_code == 502
    system.ledger.uncertain.assert_called_once()
    system.ledger.finish.assert_not_called()


def test_inconsistent_cache_measurements_are_unknown():
    result = usage_fields(dict(input_tokens=100, output_tokens=10,
        input_tokens_details=dict(cached_tokens=200),
        x_details=[dict(prompt_tokens_details=dict(cache_creation_input_tokens=10)),{}]),
        responses=True)
    assert result['prompt_tokens_details'] is None
    assert result['prompt_tokens'] == 100
