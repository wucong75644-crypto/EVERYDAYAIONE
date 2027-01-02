"""Synthetic OpenClaw schema fragments. No private fixtures or supplier I/O."""
import copy
import hashlib
import json
from uuid import uuid4

import pytest

from services import desktop_kie_prefix as prefix
from services.desktop_kie_provider import stream_kie
from tests.test_kie_cache_decisions import capture
from tests.test_long_cache import HAIKU, CLAUDE_REPLY, start, task, isolated, wire  # noqa: F401


STRING = {'type': 'string'}
FIELDS = ('token', 'cookie', 'password', 'base64', 'gatewayToken', 'pageToken')


def schema(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties)}


def payload(properties, name='sample'):
    return dict(model=HAIKU, tools=[dict(name=name, input_schema=schema(properties))],
                tool_choice={'type': 'auto'}, system=[dict(type='text', text='Guide')],
                messages=[dict(role='user', content=[dict(type='text', text='Question')])])


def test_full_fingerprint_unchanged_and_distinct():
    body = payload({k: STRING for k in FIELDS})
    pristine = copy.deepcopy(body)
    point = prefix.snapshot(body)[0]
    assert body == pristine
    digest = hashlib.sha256(prefix._wire([
        'claude-prefix-v1', HAIKU, pristine['tools'], pristine['tool_choice']]).encode())
    digest.update(prefix._wire(['system', -1, 0, pristine['system'][0]]).encode())
    assert point.digest == digest.hexdigest()
    assert point.length == len(prefix._wire([pristine['tools'], pristine['tool_choice']])) + 5
    assert len({prefix.snapshot(payload({k: STRING}))[0].digest for k in FIELDS}) == len(FIELDS)
    nested = payload({'object': {'type': 'array', 'items': {'oneOf': [schema({'base64': STRING})]}}})
    assert prefix.snapshot(nested)


@pytest.mark.parametrize('name,field,description', [
    ('message', 'media', 'Media URL/path. data: use buffer.'),
    ('message', 'buffer', 'Base64 attachment payload; data URL ok.'),
    ('pdf', 'password', 'Password for encrypted PDFs.'),
])
def test_known_descriptions_match_exact_path_and_string(name, field, description):
    declaration = dict(STRING, description=description)
    assert prefix.snapshot(payload({field: declaration}, name))
    assert not prefix.snapshot(payload({field: declaration}, 'other'))
    assert not prefix.snapshot(payload({'nested': schema({field: declaration})}, name))
    for change in [dict(description=description + ' unexpected'), dict(default='value'), dict(type='number')]:
        assert not prefix.snapshot(payload({field: declaration | change}, name))


def test_native_node_and_spawn_exceptions():
    assert prefix.snapshot(payload({'requestId': STRING}, 'nodes'))
    assert not prefix.snapshot(payload({'requestId': STRING}, 'other'))
    encoding = dict(STRING, enum=['utf8', 'base64'])
    attachments = dict(type='array', items=schema({'encoding': encoding}))
    assert prefix.snapshot(payload({'attachments': attachments}, 'sessions_spawn'))
    assert not prefix.snapshot(payload({'attachments': attachments}, 'other'))
    assert not prefix.snapshot(payload({'encoding': encoding}, 'sessions_spawn'))
    encoding['enum'].append('extra')
    assert not prefix.snapshot(payload({'attachments': attachments}, 'sessions_spawn'))


def test_cron_help_full_digest_only(monkeypatch):
    sample = 'For "at", ISO timestamps without timezone are UTC.'
    monkeypatch.setattr(prefix, '_CRON_HELP', hashlib.sha256(sample.encode()).hexdigest())
    body = payload({}, 'cron')
    tool = body['tools'][0]
    tool['description'] = sample
    assert prefix.snapshot(body)
    tool['name'] = 'other'
    assert not prefix.snapshot(body)
    tool.update(name='cron', description=sample + ' altered')
    assert not prefix.snapshot(body)


@pytest.mark.parametrize('key', ['default', 'examples', 'enum', 'const', 'description', 'x-other'])
def test_no_value_or_extension_exemption(key):
    assert not prefix.snapshot(payload({'token': dict(STRING, **{key: 'protected'})}))
    body = payload({})
    body['tools'][0]['input_schema'][key] = schema({'cookie': STRING})
    assert not prefix.snapshot(body)


@pytest.mark.parametrize('bad', ['protected', None, False, {}, [], {'type': 'integer'}])
def test_non_string_declaration_rejected(bad):
    assert not prefix.snapshot(payload({'password': bad}))


def test_no_alias_collision_or_similar_names():
    assert not prefix.snapshot(payload({'token': STRING, '__scan_field_0': {'default': 'private'}}))
    for key in ['Token', 'otherToken', 'otherBase64', 'myPassword']:
        assert not prefix.snapshot(payload({key: STRING}))


@pytest.mark.parametrize('key', FIELDS)
def test_history_and_tool_inputs_are_still_checked(key):
    body = payload({key: STRING})
    content = json.dumps({key: 'synthetic'})
    bad = payload({key: STRING})
    bad['tools'][0]['description'] = content
    assert not prefix.snapshot(bad)
    for role, block in [('assistant', dict(type='tool_use', id='call', name='sample', input={key: 'synthetic'})),
                        ('user', dict(type='tool_result', tool_use_id='call', content=content)),
                        ('user', dict(type='text', text=content))]:
        prior = prefix.snapshot(body)
        assert prefix.snapshot(dict(body, messages=body['messages'] + [
            dict(role=role, content=[block])])) == prior


async def test_redacted_zero_based_tool_index(isolated, monkeypatch, wire):
    latest = capture(monkeypatch)
    args = task()
    args['tools'][3]['function']['description'] = 'token=synthetic'
    key = str(uuid4())
    plan, info = await start(args, HAIKU, key=key)
    sent = wire(CLAUDE_REPLY)
    chunks = [c async for c in stream_kie(HAIKU, 'mock', dict(
        args, _kie_cache=plan, _kie_order=key, _kie_decision=info))]
    row = latest()
    assert row['rejected_block_type'] == 'tools' and row['rejected_block_index'] == 0
    assert row['rejected_tool_index'] == 3 and row['rejection_reason'] == 'sensitive_content'
    assert 'synthetic' not in str(row) and 'tool_3' not in str(row)
    assert len(sent) == 1 and chunks[-1].credits_consumed is not None
