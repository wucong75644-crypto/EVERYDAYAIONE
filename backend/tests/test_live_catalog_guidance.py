"""This request's schemas remain the only source of executable tool parameters."""
from copy import deepcopy
from dataclasses import replace

import pytest

from services.handlers.chat import catalog_browse, catalog_recovery, discovery
from services.handlers.chat.content_tools import discover
from services.handlers.chat.stream_setup import _browse_visibility, _usage_visibility
from services.skills.runtime import ACTIVATE_SKILL_SCHEMA
from services.task_execution.content_objects import save_schema
from services.tools import ToolPolicy, ToolRegistry, build_legacy_catalog
from tests.test_catalog_usage_24 import actor, lookup, offered


@pytest.fixture
def registry():
    return build_legacy_catalog()


@pytest.mark.parametrize('query', ('创建技能', '新增个人技能', '新建 Skill', '个人技能', '创建个人方法', '编写一个技能'))
def test_create_terms_respect_scope(registry, query):
    rows = discover(actor(), query, registry=registry)
    assert rows[0]['name'] == 'prepare_skill_draft'
    assert not any(r['name'] == 'prepare_skill_draft' for r in
                   discover(actor(authorized_tool_names=frozenset()), query, registry=registry))


@pytest.mark.parametrize('fn', [ACTIVATE_SKILL_SCHEMA['function'], save_schema(None)['function']])
def test_sampled_control_help_and_recovery_have_no_implicit_grant(registry, fn):
    name, ctx = fn['name'], actor()
    current = {name: deepcopy(fn)}
    options = dict(registry=registry, offers=current, blocked=set(), hosted=set(), restricted=True)
    exact, candidates = discovery.search(name, runtime=None, request=None, context=ctx,
                                         pending_revisions=[], **options)
    assert not candidates and exact['status'] == 'ready'
    page = lookup(registry, name, offers=current, restricted=True)
    assert page['parameters'] == exact['tools'][0]['parameters']
    assert 'capability' not in page
    assert not lookup(registry, name, offers={}, restricted=True)['ok']
    assert not lookup(registry, name, offers=current, hosted={name})['ok']
    assert not lookup(registry, name, offers=current, blocked={name})['ok']
    assert not lookup(registry, name, offers=current, action='other')['ok']
    revoked = replace(ctx, authorization_snapshot={'access_denied_reason': 'revoked'})
    assert not lookup(registry, name, offers=current, ctx=revoked)['ok']
    error = 'CONTENT_REPAIR_BODY_CHANGED' if name == 'save_task_text' else 'MODEL_TOOL_ARGUMENTS_INVALID'
    facts = catalog_recovery.recovery(ctx, dict(tool=name, error_code=error),
                                      scope=(), pending_revision=False, **options)
    assert facts['ok'] and not facts['matched'] and facts['error_code'] == error
    assert 'submission_state' not in facts
    current[name]['parameters']['properties'].clear()
    assert fn['parameters']['properties'] == page['parameters']['properties']
    visible = _usage_visibility(ctx, registry, lambda _: True, None)
    assert not visible(page, current)


def test_unknown_wire_name_is_not_a_host_control(registry):
    fn = dict(ACTIVATE_SKILL_SCHEMA['function'], name='unknown')
    assert not lookup(registry, 'unknown', offers={'unknown': fn})['ok']
    assert not lookup(registry, 'activate_skill', offers={'activate_skill': fn})['ok']


def test_capability_uses_registered_visible_definition_and_history_rechecks_it(registry):
    ctx = actor()
    name = 'generate_image'
    spec = registry.require(name)
    sample = {name: offered(registry, name, ctx)}
    row = catalog_browse.browse(ctx, {'category': catalog_browse.category_of(spec)}, scope=(),
        registry=registry, offers=sample, hosted=set(), blocked=set(), restricted=True,
        pending_revision=False)
    assert row['tools'][0]['capability'] == lookup(registry, name)['capability'] == spec.capability
    other = ToolRegistry([replace(spec, capability='different.capability')])
    for current, expected in ((registry, True), (other, False)):
        visible = _browse_visibility(ctx, current, ToolPolicy(current), lambda _: True, None)
        assert visible(row, sample) is expected
    assert 'capability' not in lookup(registry, name, hosted={name})


def test_examples_recheck_live_definition_after_settings_change(monkeypatch):
    from core.config import get_settings

    settings = get_settings()
    name = 'generate_image'
    monkeypatch.setattr(settings, 'chat_image_transparent_enabled', True)
    original = build_legacy_catalog()
    first = lookup(original, name)
    assert first['example_status'] == 'verified'
    assert 'background' in first['parameters']['properties']

    monkeypatch.setattr(settings, 'chat_image_transparent_enabled', False)
    refreshed = lookup(build_legacy_catalog(), name)
    assert 'background' not in refreshed['parameters']['properties']
    assert refreshed['example_status'] == 'verified'
    assert 'examples' not in lookup(original, name)

    monkeypatch.setattr(settings, 'chat_image_transparent_enabled', True)
    assert lookup(original, name)['example_status'] == 'verified'


@pytest.mark.parametrize('name,action,field', [
    ('generate_image', None, 'mode'), ('generate_video', None, 'prompt'),
    ('manage_scheduled_task', 'create', 'definition'), ('manage_scheduled_task', 'resume', 'task_id'),
    ('prepare_skill_draft', None, 'task_modes'),
])
def test_examples_follow_current_offer(registry, name, action, field):
    page = lookup(registry, name, action)
    assert page['example_status'] == 'verified'
    guide = page['create'] if name == 'prepare_skill_draft' else page
    assert guide['examples']['invalid']['field'] == field
    assert guide['examples']['invalid']['submission_state'] == 'not_dispatched'
    if name == 'prepare_skill_draft':
        assert 'task_modes' not in guide['examples']['valid']
        assert 'target_package_id' not in guide['examples']['valid']
    if name == 'generate_image':
        wire = offered(registry, name, actor())
        wire['parameters'] = {'type': 'object', 'required': ['content_source'],
                              'properties': {'content_source': {'type': 'object'}}}
        assert 'examples' not in lookup(registry, name, offers={name: wire})


@pytest.mark.parametrize('term,fn', [('保存方案', save_schema(None)['function']),
                                     ('保存第二稿', save_schema(None)['function']),
                                     ('启用技能', ACTIVATE_SKILL_SCHEMA['function'])])
def test_control_search_never_nominates_or_loads(registry, term, fn):
    ctx = actor()
    name = fn['name']
    # A model may find a sampled control but cannot request a new control through discovery.
    for allowed, blocked in ((True, set()), (False, set()), (True, {name})):
        result, candidates = discovery.search(term, runtime=None, request=None, context=ctx,
            registry=registry, offers={name: fn} if allowed else {}, blocked=blocked, hosted=set(),
            restricted=True, pending_revisions=[])
        assert not candidates
        assert [item['name'] for item in result['tools']] == ([name] if allowed and not blocked else [])
