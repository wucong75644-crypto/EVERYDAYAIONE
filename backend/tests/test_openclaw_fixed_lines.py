"""Offline stock prompt fixtures, OpenClaw 2026.12.27 (MIT, adjacent LICENSE).

Render buildConfiguredAgentSystemPrompt with the 41 fixture tool names, no
contextFiles, workspaceDir=/synthetic and runtimeInfo={channel,model:
'claude-haiku-5-5'}. Never use an employee profile to regenerate system.json.
"""
import json
from copy import deepcopy
from pathlib import Path

import pytest

from services.desktop_kie_prefix import snapshot
from services.enterprise_cache import approval_digest


SAMPLES = json.loads((Path(__file__).parent / 'fixtures/openclaw-2026.12.27/system.json').read_text())
LINES = [s for s in SAMPLES['webchat'].splitlines()
         if any(marker in s for marker in ('llms.txt.', 'file://', 'VIDEO_ID'))]
NO_STATUS = LINES[0].replace('`session_status` with `capabilities=true`, then ', '')
MODEL = 'claude-haiku-5-5'


def wire(text):
    return dict(model=MODEL, system=[dict(type='text', text=text)], messages=[])


@pytest.mark.parametrize('line', [*LINES, NO_STATUS])
def test_system_examples_are_exact_private_and_verbatim(line):
    assert len(LINES) == 4
    payload = wire('Header\r\n' + line + '\r\nFooter')
    before = deepcopy(payload)
    point, = snapshot(payload)
    assert payload == before
    assert point.length == len(payload['system'][0]['text'])
    assert point.digest != snapshot(wire('Header\r\nFooter'))[0].digest
    with pytest.raises(ValueError):
        approval_digest('org', MODEL, 'kie.messages', line)
    for role in ('user', 'assistant'):
        assert not snapshot(dict(model=MODEL, messages=[
            dict(role=role, content=[dict(type='text', text=line)])]))
    assert not snapshot(dict(model=MODEL, messages=[dict(role='user', content=[
        dict(type='tool_result', tool_use_id='call_x', content=line)])]))
    assert not snapshot(wire(line + ' extra'))


@pytest.mark.parametrize('suffix', [
    'file:///private/example.png', 'https://docs.openclaw.ai/llms.txt?signature=synthetic',
    'https://www.youtube.com/watch?v=OTHER', 'https://private.invalid/?x-oss-signature=test',
    'Authorization: Bearer example', 'data:image/png;base64,example',
])
def test_adjacent_real_values_stop_at_last_safe_block(suffix):
    payload = wire('Safe')
    payload['system'].append(dict(type='text', text=SAMPLES['webchat'] + '\n' + suffix))
    info = {}
    assert snapshot(payload, info) == snapshot(wire('Safe'))
    assert info['rejected_block_type'] == 'system' and info['rejected_block_index'] == 1
    assert suffix not in str(info)
