"""Catalog traversal is independent of both search ranking and candidate registration."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from services.handlers.chat import catalog_browse
from services.tools.registry import ToolRegistry
from tests.test_discovery_rank_21 import sample
from tests.test_tool_policy import context


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(catalog_browse, 'get_settings', lambda: SimpleNamespace(jwt_secret_key='unit-test'))
    monkeypatch.setattr(catalog_browse, 'time', lambda: 1000)
    return ToolRegistry(replace(sample(f'tool_{i:02d}'), catalog_groups=(f'domain_{max(i-11, 0)}',))
                        for i in reversed(range(18)))


def page(registry, *, category='domain_0', cursor=None, ctx=None, **overrides):
    args = {'mode': 'browse'}
    if category is not None:
        args['category'] = category
    if cursor is not None:
        args['cursor'] = cursor
    options = dict(scope=('actor', 'org', 'chat'), offers={}, hosted=set(), blocked=set(),
                   restricted=False, pending_revision=False)
    return catalog_browse.browse(ctx or context(), args, registry=registry, **{**options, **overrides})


def test_stable_catalog_and_category_pages(catalog):
    first = page(catalog, category=None)
    more = page(catalog, category=None, cursor=first['next_cursor'])
    assert first['categories'] + more['categories'] == [f'domain_{i}' for i in range(7)]
    assert 'next_cursor' not in more
    one = page(catalog)
    two = page(catalog, cursor=one['next_cursor'])
    three = page(catalog, cursor=two['next_cursor'])
    assert 'next_cursor' not in three
    rows = one['tools'] + two['tools'] + three['tools']
    assert [r['name'] for r in rows] == [f'tool_{i:02d}' for i in range(12)]
    assert {r['status'] for r in rows} == {'available'}
    reordered = ToolRegistry(reversed(catalog.specs()))
    assert page(reordered, cursor=one['next_cursor']) == two


def test_cursor_does_not_authorize(catalog, monkeypatch):
    token = page(catalog)['next_cursor']
    invalid = dict(ok=False, mode='browse', error='invalid_cursor', field='cursor')
    for attempt in [token+'x', token[:-1], 'other', '', '🐱']:
        assert page(catalog, cursor=attempt) == invalid
    for scope in [('other', 'org', 'chat'), ('actor', None, 'chat'), ('actor', 'org', 'other')]:
        assert page(catalog, cursor=token, scope=scope) == invalid
    assert page(catalog, cursor=token, category=None) == invalid
    assert page(catalog, cursor=token, category='domain_1') == invalid
    assert page(catalog, cursor=token, ctx=context(authorized_tool_names=frozenset())) == invalid
    modified = ToolRegistry([*catalog.specs()[:-1], replace(catalog.specs()[-1], source='new')])
    assert page(modified, cursor=token) == invalid
    monkeypatch.setattr(catalog_browse, 'time', lambda: 1900)
    assert page(catalog, cursor=token) == invalid


def test_browse_hides_unoffered_pinned_and_blocked(catalog):
    offers = {'tool_05': catalog.require('tool_05').to_schema()['function']}
    options = dict(offers=offers, hosted={'tool_04', 'tool_13'}, blocked={'tool_13'}, restricted=True)
    assert page(catalog, category=None, **options)['categories'] == ['domain_0']
    assert page(catalog, category='domain_2', **options) == page(catalog, category='unknown', **options)
    assert [(row['name'], row['status']) for row in page(catalog, **options)['tools']] == [
        ('tool_04', 'hosted'), ('tool_05', 'ready')]
    assert list(offers) == ['tool_05']


def test_hidden_definitions_leave_no_traces(catalog):
    names = frozenset(f'tool_{i:02d}' for i in range(12))
    ctx = context(authorized_tool_names=names)
    visible = ToolRegistry(s for s in catalog.specs() if s.name in names)
    assert page(catalog, ctx=ctx, category=None) == page(visible, ctx=ctx, category=None)
    assert page(catalog, ctx=ctx) == page(visible, ctx=ctx)
    token = page(catalog, ctx=ctx)['next_cursor']
    assert page(catalog, cursor=token, ctx=replace(ctx, action_limit='read'))['error'] == 'invalid_cursor'
    assert page(catalog, cursor=token, ctx=replace(ctx, authorized_tool_names=names - {'tool_11'}))[
        'error'] == 'invalid_cursor'


def test_category_is_unique_even_for_multi_group_specs():
    registry = ToolRegistry([replace(sample('first'), catalog_groups=('visible', 'subset')),
                             replace(sample('second'), domain='shared', catalog_groups=())])
    assert page(registry, category=None)['categories'] == ['shared', 'visible']
