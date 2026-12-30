import pytest

from services.desktop_inference import InferenceError
from services.desktop_kie_messages import claude_payload


def convert(messages, **kwargs):
    return claude_payload('claude-haiku-5-5', dict(messages=messages, max_tokens=420, **kwargs),
                          stream=False)


def test_visual_tool_continuation():
    calls = [dict(id=k, function=dict(name='inspect_order', arguments='{"order":"231128"}'))
             for k in ('first', 'second')]
    parts = [dict(type='image_url', image_url=dict(url=url)) for url in
             ('https://fixture.invalid/image', 'data:image/png;base64,AA==')]
    result = convert([
        dict(role='system', content='Help'),
        dict(role='user', content=parts),
        dict(role='assistant', tool_calls=calls),
        *[dict(role='tool', content='OK', tool_call_id=c['id']) for c in calls],
    ], tools=[dict(function=dict(name='inspect_order'))], tool_choice='required')
    assert result['system'][0]['text'] == 'Help'
    user, assistant, reply = result['messages']
    assert user['content'][0]['source']['type'] == 'url'
    assert user['content'][1]['source']['media_type'] == 'image/png'
    assert assistant['content'][0]['input'] == {'order': '231128'}
    assert [p['tool_use_id'] for p in reply['content']] == ['first', 'second']
    assert result['tool_choice'] == {'type': 'any'}
    assert result['tools'][0]['description'] == 'inspect_order'
    assert result['tools'][0]['input_schema']['type'] == 'object'


@pytest.mark.parametrize('part', [
    dict(type='video_url'), dict(type='image_url', image_url={'asset_id': 'unresolved'}),
    dict(type='image_url', image_url={'url': 'file:///local'}),
])
def test_unsupported_part(part):
    with pytest.raises(InferenceError):
        convert([dict(role='user', content=[part])])
