"""OpenClaw and @openclaw/ai 2026.12.27, stock config, no plugin tools.

The MIT notice is next to the fixture. Reproduce with createOpenClawTools
(config={}, disablePluginTools=true) then buildOpenAICompletionsParams for
openai-completions. Capture params.tools only, without executing a tool.
"""
import copy
import json
from pathlib import Path

import pytest

from services.desktop_chat import ChatRequest
from services.desktop_catalog import ChatModel
from services.desktop_kie_messages import build_payload
from services.desktop_kie_prefix import snapshot


def _wire():
    fixture = Path(__file__).parent / 'fixtures/openclaw-2026.12.27/tools.json'
    tools = json.loads(fixture.read_text())
    assert len(tools) == 41
    args = dict(tools=tools, messages=[dict(role='system', content='Synthetic.'),
                                      dict(role='user', content='Test')])
    name = 'claude-haiku-5-5'
    request = ChatRequest(model=name, max_tokens=128, **args)
    return build_payload(name, request.sampling(ChatModel(name, name, 1_000_000, 128_000)))


def test_native_declarations_are_not_values():
    body = _wire()
    pristine = copy.deepcopy(body)
    assert [p.kind for p in snapshot(body)] == ['system', 'text']
    assert body == pristine


@pytest.mark.parametrize('name,field', [
    ('dashboard', 'props'), ('plugins', 'reviewToken'), ('sessions', 'icon'),
    ('show_widget', 'report'), ('show_widget', None), ('portal', None),
    ('skill_library', 'files'),
])
def test_no_tool_wide_exceptions(name, field):
    body = _wire()
    tool = next(t for t in body['tools'] if t['name'] == name)
    target = tool['input_schema']['properties'][field] if field else tool
    target['description'] += ' Authorization: Bearer synthetic-example'
    info = {}
    assert not snapshot(body, info)
    assert 'synthetic-example' not in str(info)
