"""Search synthetic catalog records without dispatching a business operation."""
from dataclasses import replace

import pytest

from services.handlers.chat.content_tools import discover
from services.tools.catalog import build_tool_catalog
from services.tools.registry import ToolRegistry
from tests.test_tool_policy import context


def entry(**terms):
    from services.tools.spec import DiscoveryEntry
    return DiscoveryEntry(**terms)


def sample(name, *entries, description='示例', capability='test.sample', base='file_search'):
    spec = build_tool_catalog().require(base)
    schema = spec.to_schema()
    schema['function'].update(name=name, description=description)
    return replace(spec, name=name, capability=capability, schema=schema, discovery=entries)


def names(registry, query, **kwargs):
    return [hit['name'] for hit in discover(context(**kwargs), query, registry=registry)]


@pytest.mark.parametrize('term', ['file__search', 'file-search', 'file.unknown_name', '_file_', 'file..search'])
def test_unknown_identifier_is_not_a_partial_name_query(term):
    assert discover(context(), term) == []


def test_reviewed_terms_outrank_fallback_and_exact_name_wins():
    calc = sample('table_tools', entry(actions=('排序', '求和', '汇总'), objects=('金额', '列'),
                                      purposes=('本地计算', '表格分析'), aliases=('按数值排列', 'SUM')),
                  capability='table.compute')
    report = sample('word_writer', entry(actions=('导出', '汇总'), objects=('Word',)))
    fallback = build_tool_catalog().require('code_execute')
    registry = ToolRegistry([report, fallback, calc])
    for term in ('排序', '按金额排序', '按列求和', '按数值排列', '本地计算', '表格分析', ' sum ', ' TABLE.COMPUTE '):
        assert names(registry, term)[0] == 'table_tools'
    assert names(registry, '导出 Word')[0] == 'word_writer'
    assert names(registry, '汇总')[:2] == ['table_tools', 'word_writer']
    assert names(registry, ' CODE_EXECUTE ') == ['code_execute']
    assert 'code_execute' in names(registry, '沙盒')
    assert names(registry, '导出 Word', authorized_tool_names=frozenset({'table_tools'})) == []


@pytest.mark.parametrize('description', ['生成素材', '剪辑已有视频不适用。读取知识库请参考另一个工具。'])
def test_negative_example_does_not_promote_a_neighbor(description):
    video = sample('generate_video', entry(actions=('生成',), objects=('视频',), exclusions=('剪辑',)),
                   description=description)
    wiki = sample('wiki_read', entry(actions=('读取',), objects=('知识库',), aliases=('知识检索',)))
    registry = ToolRegistry([video, wiki])
    assert names(registry, '剪辑已有视频') == []
    assert names(registry, '生成视频') == ['generate_video']
    assert names(registry, '读取知识库') == names(registry, '知识检索') == ['wiki_read']


def test_weak_object_and_lone_secondary_action_do_not_boost_a_write():
    read = sample('read_rows', entry(actions=('读', '只读'), objects=('表', '记录')))
    delete = sample('delete_rows', entry(actions=('删除',), objects=('表', '记录')))
    registry = ToolRegistry([delete, read])
    assert names(registry, '只读该记录，不要删除') == ['read_rows']
    assert names(registry, '读表但不删除') == ['read_rows']
    assert names(registry, '删除记录') == ['delete_rows']


def test_mixed_tool_only_matches_currently_offered_actions():
    task = sample('manage_scheduled_task', entry(action='list', actions=('列举',), objects=('计划',)),
                  entry(action='delete', actions=('移除',), objects=('计划',)), base='manage_scheduled_task')
    registry = ToolRegistry([task])
    assert names(registry, '移除计划') == [task.name]
    assert names(registry, '移除计划', action_limit='read') == []
    assert names(registry, '列举计划', action_limit='read') == [task.name]


def test_hidden_identifier_indistinguishable_from_absence_and_stable_limit():
    tools = [sample(f'public_{i}', entry(purposes=('汇总',))) for i in reversed(range(7))]
    hidden = sample('public__hidden', entry(purposes=('汇总',)), capability='sample.secret')
    allowed = frozenset(t.name for t in tools)
    both = ToolRegistry([hidden, *tools])
    for key in ('public__hidden', 'sample.secret', '汇总'):
        assert discover(context(authorized_tool_names=allowed), key, registry=both) == discover(
            context(), key, registry=ToolRegistry(tools))
    assert names(both, '汇总', authorized_tool_names=allowed) == [f'public_{i}' for i in range(5)]


def test_legacy_object_is_not_enough_for_an_unrelated_goal():
    registry = build_tool_catalog()
    for term in ('视频', '生成短视频', '生成视频'):
        assert 'generate_video' in names(registry, term)
    for term in ('剪辑已有视频', 'edit video', '剪辑生成视频'):
        assert 'generate_video' not in names(registry, term)
    assert 'code_execute' not in names(registry, '各平台订单数')
    assert 'web_search' not in names(registry, '知识库')
    assert 'web_search' in names(registry, '搜索互联网')
    assert 'restore_file' in names(registry, '找回文件')


def test_no_join_across_distinct_actions_or_unrelated_aliases():
    tool = sample('catalog_lookup', entry(actions=('读取',), objects=('记录',)),
                  entry(actions=('撤销',), objects=('提醒',), aliases=('撤销提醒',)))
    registry = ToolRegistry([tool])
    assert names(registry, '撤销记录') == []
    assert names(registry, '读取提醒') == []
    assert names(registry, '撤销提醒') == [tool.name]


def test_one_action_projection_per_eligible_definition(monkeypatch):
    from services.tools.policy import ToolPolicy
    task = sample('manage_scheduled_task', entry(action='list', actions=('列出',), objects=('计划',)),
                  base='manage_scheduled_task')
    calls = []
    original = ToolPolicy.offered_actions

    def count(self, spec, ctx):
        calls.append(spec.name)
        return original(self, spec, ctx)

    monkeypatch.setattr(ToolPolicy, 'offered_actions', count)
    assert names(ToolRegistry([task]), '列出计划', action_limit='read') == [task.name]
    assert calls == [task.name]


@pytest.mark.parametrize('term', ['生成图片', '生成一张图片', '图片生成', 'generate image', '生成短视频'])
def test_legacy_generation_keeps_supported_uses(term):
    assert ('generate_video' if '视频' in term else 'generate_image') in names(build_tool_catalog(), term)


def test_leading_public_alias_precedes_mentions_in_other_text():
    registry = build_tool_catalog()
    assert names(registry, '查看文件但不删除文件') == ['code_execute']
    assert names(registry, '查找文件，不要删除文件') == ['file_search']
    assert names(registry, '删除文件') == ['file_delete']
    assert names(registry, '设置提醒') == ['manage_scheduled_task']
    assert names(registry, '设置提醒', action_limit='read') == []
    assert names(registry, '定时任务', action_limit='read') == ['manage_scheduled_task']


@pytest.mark.parametrize('term', ['查找文件并读取文件', '读取文件并查找文件', '查找文件、读取文件',
                                  '查找文件和删除文件', '删除文件并查找文件'])
def test_multiple_positive_query_terms_keep_both_candidates(term):
    result = names(build_tool_catalog(), term)
    assert {'file_search', 'file_delete' if '删除' in term else 'code_execute'} <= set(result)
