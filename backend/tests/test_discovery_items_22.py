"""A discovery result describes one offer; it cannot dispatch or grant."""
from dataclasses import replace

import pytest

from services.handlers.chat.discovery import classify
from services.tools.catalog import build_tool_catalog
from services.tools.model_contracts import offered_schema
from services.tools.policy import ToolPolicy
from services.tools.registry import ToolRegistry
from services.tools.spec import DiscoveryEntry
from tests.test_tool_policy import context


def catalogue(*names):
    base = build_tool_catalog()
    shared = DiscoveryEntry(purposes=('汇总',))
    return ToolRegistry(replace(base.require(name), discovery=(shared,)) for name in names)


def lookup(registry, offers, query='汇总', *, ctx=None, **changes):
    options = dict(hosted=set(), blocked=set(), restricted=False, pending_revision=False)
    return classify(ctx or context(), query, registry=registry, offers=offers, **{**options, **changes})


def test_mixed_discovery_loads_only_new_candidates():
    registry = catalogue('file_search', 'web_search', 'code_execute', 'generate_image')
    offers = {'file_search': registry.require('file_search').to_schema()['function']}
    page, added = lookup(registry, offers, hosted={'web_search'}, pending_revision=True)
    assert page['status'] == 'mixed'
    assert {r['name']: r['status'] for r in page['tools']} == {
        'file_search': 'ready', 'web_search': 'hosted',
        'code_execute': 'check_next_turn', 'generate_image': 'prerequisite',
    }
    assert all(set(row) == {'name', 'description', 'status'} for row in page['tools'])
    assert added == {'code_execute'}


@pytest.mark.parametrize('restricted', [True, False])
def test_only_current_authority_counts(restricted):
    registry = catalogue('web_search', 'file_search', 'code_execute')
    allowed = context(authorized_tool_names=frozenset({'file_search', 'code_execute'}))
    page, added = lookup(registry, {}, ctx=allowed, hosted={'web_search'},
                         blocked={'code_execute'}, restricted=restricted)
    assert page['status'] == ('no_match' if restricted else 'check_next_turn')
    assert added == (set() if restricted else {'file_search'})
    assert [x['name'] for x in page['tools']] == sorted(added)


def test_ready_and_hosted_never_enter_the_load_set():
    registry = catalogue('web_search', 'file_search')
    offers = {s.name: s.to_schema()['function'] for s in registry.specs()}
    page, added = lookup(registry, offers, restricted=True)
    assert page['status'] == 'ready' and len(page['tools']) == 2 and not added
    page, added = lookup(registry, {}, hosted=set(offers))
    assert page['status'] == 'hosted' and not added


@pytest.mark.parametrize('wire,live', [(None, 'read'), ('read', None)])
def test_fuzzy_action_not_reintroduced_after_scope_change(wire, live):
    name = 'manage_scheduled_task'
    spec = replace(build_tool_catalog().require(name), discovery=(
        DiscoveryEntry(action='create', aliases=('创建日程',)),
        DiscoveryEntry(action='list', aliases=('查看日程',)),
    ))
    registry = ToolRegistry([spec])
    function = offered_schema(spec, context(action_limit=wire), ToolPolicy(registry))['function']
    page, added = lookup(registry, {name: function}, '创建日程', ctx=context(action_limit=live))
    assert page['status'] == 'no_match' and not added
    page, added = lookup(registry, {name: function}, '查看日程', ctx=context(action_limit=live))
    assert page['status'] == 'ready' and '创建' not in page['tools'][0]['description'] and not added


@pytest.mark.parametrize('wire,live', [(None, 'read'), ('read', None)])
def test_optional_effect_lookup_intersects_sampled_and_current(wire, live):
    name = 'knowledge_read'
    spec = replace(build_tool_catalog().require(name), discovery=(
        DiscoveryEntry(aliases=('阅读',)),
        DiscoveryEntry(action='materialize', aliases=('生成副本',)),
    ))
    registry = ToolRegistry([spec])
    ctx = context(feature_flags={'knowledge_refs_present': True})
    function = offered_schema(spec, replace(ctx, action_limit=wire), ToolPolicy(registry))['function']
    live_ctx = replace(ctx, action_limit=live)
    page, added = lookup(registry, {name: function}, '生成副本', ctx=live_ctx)
    assert page['status'] == 'no_match' and not added
    page, added = lookup(registry, {name: function}, '阅读', ctx=live_ctx)
    assert page['status'] == 'ready' and 'materialize' not in page['tools'][0]['description'] and not added


def test_no_entitlement_means_no_rows_even_if_sampled_or_pending():
    registry = catalogue('file_search', 'generate_image', 'web_search')
    page, added = lookup(registry, {'file_search': registry.require('file_search').to_schema()['function']},
                         ctx=context(authorized_tool_names=frozenset()), hosted={'web_search'},
                         pending_revision=True)
    assert page == {'ok': True, 'tools': [], 'status': 'no_match'} and not added
