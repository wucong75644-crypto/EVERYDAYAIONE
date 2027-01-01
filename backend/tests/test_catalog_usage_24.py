"""Read-only guides use the model's actual offer, not a name as permission."""
from copy import deepcopy
from dataclasses import replace

import pytest

from services.tools import ToolPolicy, ToolRegistry, build_legacy_catalog
from services.tools.model_contracts import offered_schema, project_model_tool, offered_argument_error
from tests.test_tool_policy import context


@pytest.fixture
def catalog():
    return build_legacy_catalog()


def actor(**changes):
    return context(feature_flags={**context().feature_flags, 'skill_catalog_enabled': True,
                                 'skill_chat_creation_enabled': True}, **changes)


def offered(registry, name, ctx):
    return project_model_tool(offered_schema(registry.require(name), ctx, ToolPolicy(registry)))['function']


def lookup(registry, name, action=None, *, ctx=None, **options):
    from services.handlers.chat.catalog_usage import usage
    ctx = ctx or actor()
    args = {'mode': 'usage', 'tool': name}
    if action is not None:
        args['action'] = action
    defaults = dict(hosted=set(), blocked=set(), restricted=False, pending_revision=False)
    if 'offers' not in options:
        options['offers'] = {name: offered(registry, name, ctx)}
    return usage(ctx, args, registry=registry, scope=('user', 'org', 'chat'), **{**defaults, **options})


def test_model_description_preserves_exact_personal_keys(catalog):
    description = offered(catalog, 'prepare_skill_draft', actor())['description']
    for alias in ('target package_id', 'expected_revision', 'expected_draft_version'):
        assert alias not in description
    for key in ('target_package_id', 'expected_target_revision', 'expected_target_draft_version'):
        assert key in description


@pytest.mark.parametrize('name,action,field', [
    ('web_search', None, 'q'), ('file_search', None, 'keyword'),
    ('manage_scheduled_task', 'list', 'action'), ('manage_scheduled_task', 'pause', 'task_id'),
    ('manage_scheduled_task', 'delete', 'task_id'), ('prepare_skill_draft', None, 'expected_target_draft_version'),
    ('code_execute', None, 'code'), ('file_delete', None, 'file_ids'),
])
def test_example_pair_is_checked_against_real_shape(catalog, name, action, field):
    page = lookup(catalog, name, action)
    assert page['ok'] and page['status'] == 'ready' and page['example_status'] == 'verified'
    examples = page['examples']
    params = offered(catalog, name, actor())['parameters']
    assert not offered_argument_error(name, examples['valid'], params)
    invalid = examples['invalid']
    assert invalid['field'] == field and invalid['code'] == 'MODEL_TOOL_ARGUMENTS_INVALID'
    assert offered_argument_error(name, invalid['arguments'], params)
    if name == 'web_search':
        assert examples['valid']['query'] == invalid['arguments']['q']
    if name == 'prepare_skill_draft':
        from services.skills.chat_creation import ChatSkillCandidate
        candidate = ChatSkillCandidate.model_validate(examples['valid'])
        assert candidate.expected_target_draft_version == 0
    if action:
        from services.scheduler.task_definition_input import validate_task_tool_arguments, TaskDefinitionInputError
        validate_task_tool_arguments(examples['valid'])
        with pytest.raises(TaskDefinitionInputError):
            validate_task_tool_arguments(invalid['arguments'])


def test_recheck_narrowing_and_recovery(catalog):
    name = 'manage_scheduled_task'
    opts = {name: offered(catalog, name, actor())}
    before = deepcopy(opts)
    denied = lookup(catalog, 'unknown', offers={})
    for live, source in [(actor(action_limit='read'), opts),
                         (actor(), {name: offered(catalog, name, actor(action_limit='read'))})]:
        assert lookup(catalog, name, 'delete', offers=source, ctx=live) == denied
        page = lookup(catalog, name, 'list', offers=source, ctx=live)
        assert 'delete' not in str(page)
        assert page['parameters']['properties']['action']['enum'] == ['list']
    assert before == opts


def test_unavailable_and_unknown_do_not_disclose_existence(catalog):
    denied = lookup(catalog, 'unknown', offers={})
    assert not denied['ok']
    assert lookup(catalog, 'web_search', ctx=actor(authorized_tool_names=frozenset())) == denied
    assert lookup(catalog, 'web_search', offers={}, restricted=True) == denied
    assert lookup(catalog, 'web_search', 'bogus') == denied
    for options in [{'hosted': {'web_search'}}, {'offers': {}}]:
        result = lookup(catalog, 'web_search', **options)
        assert 'parameters' not in result and 'examples' not in result


def test_version_or_shape_change_cannot_reuse_sample(catalog):
    name = 'web_search'
    full = lookup(catalog, name)
    changed = offered(catalog, name, actor())
    changed['parameters']['properties']['query']['enum'] = ['custom']
    replacement = ToolRegistry([replace(catalog.require(name), source='other')])
    code = offered(catalog, 'code_execute', actor())
    code['parameters']['properties']['code']['enum'] = ['print(1)']
    for page in (lookup(replacement, name), lookup(catalog, name, offers={name: changed}),
                 lookup(catalog, 'code_execute', offers={'code_execute': code})):
        assert page['ok'] and page['example_status'] == 'missing' and 'examples' not in page
        assert page['version'] != full['version']


def test_pause_only_omits_sibling_fields_and_never_rebuilds_catalog(catalog, monkeypatch):
    name = 'manage_scheduled_task'
    function = offered(catalog, name, actor())
    function['parameters']['properties']['action']['enum'] = ['pause']
    monkeypatch.setattr('services.tools.catalog.build_tool_catalog',
                        lambda: pytest.fail('usage rebuilt catalog'))
    for action in ('pause', None):
        page = lookup(catalog, name, action, offers={name: function})
        assert set(page['parameters']['properties']) == {'action', 'task_id', 'task_name'}
        assert not any(term in str(page) for term in ('delete', 'create', '删除', '创建', 'definition'))
        if action:
            assert page['example_status'] == 'verified'
    assert 'definition' in function['parameters']['properties']


@pytest.mark.parametrize('keyword,expected', [
    ('销售月报', '汇总报告，非逐行明细'), ('销售明细', '原始明细，非汇总报告'),
    ('新版销售明细', '新版本数据，可据此另行生成新版月报'),
    ('已生成月报', '已有成果，版本与范围相符时可复用'),
    ('策划稿件', '稿件，不代表批准'), ('批准记录', '批准记录，不代表成图'), ('成图', '已生成的图片'),
])
def test_isolated_file_examples_only_describe_receipts(monkeypatch, catalog, keyword, expected):
    from services.tools.definitions import usage
    sample = usage.Example({'keyword': keyword}, {'keyword': [keyword]}, 'keyword',
                           '仅合成资料，未搜索或授权', expected)
    monkeypatch.setattr(usage, '_sample', lambda *args: sample)
    page = lookup(catalog, 'file_search')
    assert page['examples']['synthetic'] and page['examples']['valid'] == {'keyword': keyword}
    assert page['returns'] == expected
    assert lookup(catalog, 'plan_ecommerce_images', offers={}) == lookup(catalog, 'unknown', offers={})
    assert 'examples' not in lookup(catalog, 'file_search', offers={})


@pytest.mark.parametrize('attribute', ['effects', 'policy_rules', 'schema_variants'])
def test_guide_follows_full_discovery_version(catalog, attribute):
    spec = catalog.require('web_search')
    change = {'effects': ('changed',), 'policy_rules': replace(spec.policy_rules, plan_allowed=False),
              'schema_variants': {'alternative': spec.to_schema()}}[attribute]
    revised = ToolRegistry([replace(spec, **{attribute: change})])
    page = lookup(revised, spec.name)
    assert page['version'] != lookup(catalog, spec.name)['version']
    assert page['ok'] and page['example_status'] == 'missing' and 'examples' not in page


@pytest.mark.parametrize('action,fields,confirmation', [
    ('search', {'query', 'max_results'}, False),
    ('create_comment', {'content', 'url', 'url_ref'}, True),
    ('create_post', {'title', 'content', 'media', 'visibility', 'tags', 'url', 'url_ref'}, True),
    ('set_like', {'liked', 'url', 'url_ref'}, False),
    ('upload_video', {'content', 'title', 'media', 'visibility', 'tags', 'category_id', 'original', 'source_url'}, True),
])
def test_reach_only_selected_action(catalog, action, fields, confirmation):
    ctx = context(feature_flags={'agent_reach_enabled': True})
    name = 'agent_reach'
    offer = offered(catalog, name, ctx)
    page = lookup(catalog, name, action, ctx=ctx, offers={name: offer})
    assert ('操作者确认' in page['description']) == confirmation
    assert 'list_connections' not in str(page)
    assert set(page['parameters']['properties']) == fields | {'task', 'action', 'platform', 'connection_id'}
    props = page['parameters']['properties']
    if action != 'search':
        assert not {'auto', 'web', 'rss', 'exa'} & set(props['platform']['enum'])
    if action == 'upload_video':
        assert set(props['platform']['enum']) == {'bilibili', 'youtube', 'xiaohongshu'}
        assert 'image' not in props['media']['items']['properties']['role']['enum']
    if action == 'create_post':
        assert 'youtube' not in props['platform']['enum']
        assert 'reddit' in props['platform']['enum']
        assert all(term in page['description'] for term in ('Reddit', '正文', '标题', '/r/<社区>'))
        for key in ('url', 'url_ref'):
            assert '互斥' in props[key]['description']
            assert key not in page['parameters']['required']
        assert props['media']['items']['properties']['role']['enum'] == ['image']
        assert '评论' not in str(page) and '点赞' not in str(page)
    offer['parameters']['properties']['action']['enum'] = [action]
    restricted = lookup(catalog, name, ctx=ctx, offers={name: offer})
    assert restricted['parameters'] == page['parameters']
    assert restricted['description'] == page['description']
    if confirmation:
        denied = replace(ctx, confirmation_available=False)
        assert lookup(catalog, name, action, ctx=denied, offers={name: offer}) == lookup(catalog, 'unknown', offers={})


@pytest.mark.parametrize('fields', [{}, {'query': '  '}])
def test_explicit_search_validates_before_auto_fallback(catalog, fields):
    from services.agent.agent_reach.contracts import ReachRequest
    from services.agent.agent_reach.service import resolve
    ctx = context(feature_flags={'agent_reach_enabled': True})
    name = 'agent_reach'
    search = lookup(catalog, name, 'search', ctx=ctx)
    args = dict(task='合成条件', action='search', **fields)
    assert offered_argument_error(name, args, search['parameters'], public=True) is None
    assert '原生校验要求非空 query' in search['description']
    with pytest.raises(ValueError, match='搜索必须指定query'):
        ReachRequest.model_validate(args)
    from services.agent.agent_reach.contracts import ReachError
    with pytest.raises(ReachError, match='query'):
        resolve(ReachRequest.model_validate(dict(args, action='auto')))
    assert resolve(ReachRequest(task='private', query='public')).query == 'public'
    assert '非空 query' in lookup(catalog, name, 'auto', ctx=ctx)['description']

@pytest.mark.parametrize('name,action', [
    ('manage_scheduled_task', 'update'), ('restore_file', None),
    ('list_personal_skills_for_edit', None), ('get_personal_skill_for_edit', None),
    *(('agent_reach', a) for a in ('auto', 'search', 'set_like', 'create_comment')),
])
def test_reviewed_examples_are_valid_only_for_current_action(catalog, name, action):
    ctx = context(feature_flags={'agent_reach_enabled': True}) if name == 'agent_reach' else actor()
    page = lookup(catalog, name, action, ctx=ctx)
    assert page['example_status'] == 'verified'
    pair = page['examples']
    assert not offered_argument_error(name, pair['valid'], page['parameters'])
    assert offered_argument_error(name, pair['invalid']['arguments'], page['parameters'])
