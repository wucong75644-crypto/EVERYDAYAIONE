"""Live control help and host-bound repair pairs."""
from copy import deepcopy

import pytest

from services.task_execution.direct_loop import RESUME_SCHEMA
from services.task_execution.request_resolution import response_schema
from services.tools import build_legacy_catalog
from services.tools.definitions.recovery import recovery_guide
from tests.test_catalog_usage_24 import lookup
from tests.test_recovery_guide_25 import receipt
from tests.test_recovery_entry_25 import HELP, WEB, DISCOVER, session


def test_resume_uses_live_shape_only():
    spec = deepcopy(RESUME_SCHEMA['function'])
    registry = build_legacy_catalog()
    name = spec['name']
    spec['parameters']['properties']['relation']['enum'] = ['amend']
    offers = {name: spec}
    page = lookup(registry, name, offers=offers)
    assert page['parameters'] == spec['parameters'] and 'capability' not in page
    assert not lookup(registry, name, offers={})['ok']
    assert not lookup(registry, name, offers=offers, blocked={name})['ok']
    assert not lookup(registry, name, offers=offers, hosted={name})['ok']


def test_live_schema_examples_are_not_verified_pairs():
    fn = response_schema()['function']
    name = fn['name']
    fn['parameters']['examples'] = [{'purpose': 'clarification', 'text': '选择哪一项？'}]
    registry = build_legacy_catalog()
    page = lookup(registry, name, offers={name: fn})
    assert page['example_status'] == 'embedded' and 'examples' not in page
    fn['parameters'].pop('examples')
    assert lookup(registry, name, offers={name: fn})['example_status'] == 'missing'


@pytest.mark.parametrize('fields,path,key', [
    (['path'], 'path', 'path'),
    (['query'], 'query', 'query_correction'),
    (['query', 'path', 'file_pattern'], 'query', 'mixed'),
    ([], 'query', None),
    (None, 'query', None),
])
def test_case_selection_uses_fields_and_never_guesses(fields, path, key):
    guide = lookup(build_legacy_catalog(), 'file_search')
    facts = receipt(remaining=1)
    facts['issues'] = [{'path': '$.' + path}]
    if fields is not None:
        facts['argument_fields'] = frozenset(fields)
    page = recovery_guide(guide, HELP['error_code'], facts)
    if key:
        assert page['examples'] == guide[key]['examples']
    else:
        assert 'examples' not in page


async def test_capture_tracks_shape_without_echoing_input(monkeypatch):
    prepared, send = await session(monkeypatch)
    await send(WEB, {'q': 'private'}, 'bad')
    fact = prepared.recovery_receipts.errors['bad'][-1]
    assert fact['argument_fields'] == {'q'} and 'private' not in str(fact)
    page = await send(DISCOVER, dict(HELP, call_id='bad'), 'next')
    assert 'argument_fields' not in page and page['example_status'] == 'verified'
