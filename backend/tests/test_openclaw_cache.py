"""Drive the client parser from real backend routes with synthetic transport."""
import json
import os
from pathlib import Path
import subprocess

import pytest
from pydantic import ValidationError

from services.desktop_chat import ChatRequest
from tests.test_desktop_chat import PATH, QUESTION, part, system  # noqa: F401

MARK = dict(cache_control={'type': 'ephemeral'})


def test_native_client(system, tmp_path):
    schema = dict(type='object', properties={'cache_control': {'type': 'string'}})
    tool = dict(type='function', function=dict(name='local_status', parameters=schema))
    history = [dict(role='system', content=[dict(type='text', text=t, **MARK)
                                            for t in ('固定', '前缀')], **MARK),
               *QUESTION['messages']]
    rows = []
    for i, (read, write, ordinary) in enumerate([
            (0, 4763, 8), (4746, 17, 8), (None, None, 4771), (0, 0, 4771), (4746, None, 25)]):
        body = dict(QUESTION, messages=history, tools=[tool | MARK], store=False,
                    prompt_cache_key='ignored', prompt_cache_retention='ignored', **MARK)
        counts = dict(prompt_tokens=4771, completion_tokens=4, total_tokens=4775)
        if read is not None:
            counts['prompt_tokens_details'] = dict(cached_tokens=read)
            if write is not None:
                counts['prompt_tokens_details']['cache_creation_input_tokens'] = write
        call = dict(id='call1', type='function',
                    function=dict(name='local_status', arguments='{"cache_control":"ok"}'))
        if i == 0:
            events = [part(tool_calls=[dict(call, index=0)]), part('tool_calls')]
        else:
            events = [part(content='ok'), part('stop')]
        system.events = [*events, dict(usage=counts), '[DONE]']
        if i % 2 == 0:
            body.update(stream=True, stream_options=dict(include_usage=True))
        response = system.client.post(PATH, json=body, headers={'Idempotency-Key': f'xl-cache-test-00{i}'})
        assert response.status_code == 200, response.text
        sent = system.posted[-1]
        assert sent['tools'] == [tool] and sent['messages'][0]['content'] == '固定前缀'
        assert not MARK.keys() & sent.keys() and 'prompt_cache_key' not in sent
        if i:
            assert sent['messages'][-2:] == [{k: v for k, v in m.items() if v is not None}
                                               for m in history[-2:]]
        if body.get('stream'):
            lines = [s[6:] for s in response.text.splitlines() if s.startswith('data: ')]
            assert lines.pop() == '[DONE]'
            chunks = list(map(json.loads, lines))
            [final] = [c for c in chunks if c.get('usage')]
            assert final is chunks[-1] and final['choices'] == []
            assert chunks[-2]['choices'][0]['finish_reason'] == ('stop' if i else 'tool_calls')
            usage = final['usage']
        else:
            usage = response.json()['usage']
        assert usage == counts
        rows.append([f'route-{i}', usage, ordinary, read, write or 0])
        if not i:
            history.extend([dict(role='assistant', content=None, tool_calls=[call]),
                            dict(role='tool', tool_call_id='call1', content=call['function']['arguments'])])
        else:
            history.extend([dict(role='assistant', content='ok'), dict(role='user', content='继续')])
    assert len(system.posted) == system.ledger.finish.call_count == len(rows)
    path = tmp_path / 'usage.json'
    path.write_text(json.dumps(rows))
    subprocess.run(['node', '--test', Path(__file__).with_name('xiaolan-cache-contract.test.mjs')],
                   check=True, env=dict(os.environ, XL_CACHE_FIXTURES=str(path)))


@pytest.mark.parametrize('extra', [dict(store=True), dict(previous_response_id='private')])
def test_no_provider_session(extra):
    with pytest.raises(ValidationError):
        ChatRequest(**QUESTION, **extra)
