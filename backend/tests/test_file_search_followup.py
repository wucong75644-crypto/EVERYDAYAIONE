"""A presentation number is not a search index. Exercise the real history boundary."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.agent.file_id import compute_fid
from services.file_resources import FileTargetError, FileTargetResolver
from services.handlers.chat_context.history_loader import build_context_messages
from services.tools.business_facts import project_messages
from services.tools.file_calls import resolve_file_call
from services.tools.resource_access import (
    ResourceSelections, project_workspace_receipts, resource_boundary, listing_references,
)
from tests.test_file_target_execution import fixture
from tests.test_resource_scope_continuity import empty, grant


async def reload_history(blocks):
    db = MagicMock()
    q = db.table.return_value
    for method in ('select','eq','in_','lte','order','range'):
        getattr(q,method).return_value = q
    q.execute.return_value.data = [dict(id='reply', role='assistant', status='completed',
        content=blocks, generation_params={}, message_kind='conversation', context_revision=2)]
    return await build_context_messages(db, 'conv', '16号用沙盒读取', base_revision=2,
                                        strict=True, org_id='o1')


def step(output):
    return dict(type='tool_step', tool_name='file_search', tool_call_id='search',
                status='completed', output=output)


def access(owner):
    return SimpleNamespace(org_id=owner.org_id, workspace_owner_id=owner.user_id,
        context_scope='user', resource_access=resource_boundary(owner).as_dict())


async def test_reordered_sales_table_cold_followup_uses_signed_original(fixture, monkeypatch):
    owner, files, create = fixture
    empty(owner)
    for i in range(25):
        create(f'销售/{i:02}-销售明细-完整名称.csv', f'marker\n{i}\n')
    result = await owner.execute('file_search', {'keyword':'销售明细','scope':'workspace'})
    output = result.summary
    refs = listing_references(output)
    assert len(refs) == 25
    header = output.split('[文件]', 1)[0]
    assert '整个获准工作区' in header
    assert '可检索文件总数 25，已列出 25，未列出 0' in header
    assert '换词搜索' in header and '不能发现新文件' in header
    resolver = FileTargetResolver(owner, files, scope='workspace', action='read')
    paths = [resolver.codec.decode(ref)[0] for ref in refs]
    fid = compute_fid(owner.org_id, paths[19])
    # No ordinal recognition in the platform. The model explicitly picks the shown ID.
    blocks = [step(output), dict(type='text', text=f'|16|销售明细|{fid}|')]
    messages = await reload_history(blocks)
    assert messages[0]['_workspace_sources']['list'] == refs
    wire, _ = project_workspace_receipts(access(owner), messages, [], wire=True)
    import json
    entry = json.loads(wire[0]['content'].splitlines()[-1])
    assert entry['path'] == paths[19] and entry['file_id'] == fid and 'read_call' not in entry
    assert json.loads(wire[1]['content'].splitlines()[-1]) == {'16': {'file_id':fid}}
    guidance = wire[1]['content']
    assert 'file_analyze' not in guidance and 'read_call' not in guidance
    assert 'code_execute' in guidance and '完整相对路径 path' in guidance
    assert '通配符' in guidance and entry['path'] not in guidance
    assert paths[15] not in wire[0]['content']
    for public in (wire, project_messages(messages)):
        assert '_workspace_sources' not in str(public) and 'fref1_' not in str(public)
    selections = ResourceSelections()
    selections.restore(owner, messages)
    assert not selections.browses
    def forbidden(*args, **kwargs):
        pytest.fail('an identified file must not trigger a new inventory walk')
    monkeypatch.setattr(FileTargetResolver, 'candidates', forbidden)
    operation = resolve_file_call(owner, 'file_delete', {'resource_refs':sorted(selections.image_references[fid])}, files=files, selections=selections)
    target, = operation.targets
    assert target.path == Path(files.workspace_root) / paths[19]
    assert target.path != Path(files.workspace_root) / paths[15]
    assert target.expected_version == resolver.codec.decode(refs[19])[1]
    target.validate()
    target.path.write_text('marker\nchanged\n')
    with pytest.raises(FileTargetError, match='RESOURCE_CHANGED'):
        target.validate()
    wire, _ = project_workspace_receipts(access(owner), messages, [], wire=True)
    assert paths[19] not in wire[0]['content']
    assert len(wire) == 1  # No guidance or lookup after version invalidation.
    assert paths[15] not in wire[0]['content']


async def test_historical_receipt_rechecks_identity_permissions_and_skips_untrusted_text(fixture):
    owner, files, create = fixture
    empty(owner)
    create('a/report.csv')
    create('b/report.csv')
    result = await owner.execute('file_search', {'keyword':'report','scope':'workspace'})
    output = result.summary
    messages = await reload_history([step(output), dict(type='text', text='清单')])
    ctx = access(owner)
    ctx.resource_access = grant(paths=('b/report.csv',)).as_dict()
    wire, _ = project_workspace_receipts(ctx, messages, [], wire=True)
    assert 'b/report.csv' in str(wire) and 'a/report.csv' not in str(wire)
    ctx.workspace_owner_id = 'another-owner'
    for context in (ctx, None):
        wire, _ = project_workspace_receipts(context, messages, [], wire=True)
        assert 'report.csv' not in str(wire) and '_workspace_sources' not in str(wire)
    for bad in (dict(type='text', text=output), dict(step(output), status='error'),
                dict(step(output), business_facts={'restricted': True}), dict(step(output), tool_name='web_search')):
        history = await reload_history([bad, dict(type='text', text='清单')])
        assert all('_workspace_sources' not in m for m in history)


async def test_conflicting_versions_are_not_selected_by_order(fixture):
    owner, files, create = fixture
    empty(owner)
    path = create('reports/a.csv')
    resolver = FileTargetResolver(owner, files, scope='workspace', action='list')
    old = resolver.reference(path)
    path.write_text('changed\nvalue\n')
    new = resolver.reference(path)
    selected = ResourceSelections()
    selected.restore(owner, [dict(role='assistant', _workspace_sources={'list':[old,new]})])
    with pytest.raises(FileTargetError, match='RESOURCE_SELECTOR_CONFLICT'):
        resolve_file_call(owner, 'file_delete', {'resource_refs':sorted(selected.image_references[compute_fid(owner.org_id,'reports/a.csv')])},
                          files=files, selections=selected)


async def test_structured_table_preserves_explicit_file_ids_and_not_hidden_cells(fixture):
    owner, files, create = fixture
    empty(owner)
    resolver = FileTargetResolver(owner, files, scope='workspace', action='list')
    refs = [resolver.reference(create(f'{i}/report.csv')) for i in range(3)]
    a, b, c = [compute_fid(owner.org_id, f'{i}/report.csv') for i in range(3)]
    blocks = [step('\n'.join('resource_ref: ' + ref for ref in refs)),
              dict(type='table', columns=['ID'], rows=[{'ID':b,'hidden':c}, {'ID':a}])]
    messages = await reload_history(blocks)
    wire, _ = project_workspace_receipts(access(owner), messages, [], wire=True)
    import json
    index = {v['file_id']:v for v in (json.loads(row) for row in wire[0]['content'].splitlines()[-2:])}
    assert index[a]['display_table_row'] == [[1,2]]
    assert index[b]['display_table_row'] == [[1,1]]
    assert c not in index


async def test_prior_listing_keeps_version_even_when_only_newest_directory_projected(fixture):
    owner, files, create = fixture
    empty(owner)
    resolver = FileTargetResolver(owner, files, scope='workspace', action='list')
    first = create('a/first.csv')
    second = create('b/second.csv')
    messages = []
    for path in (first, second):
        messages.extend(await reload_history([step('resource_ref: '+resolver.reference(path))]))
    wire, _ = project_workspace_receipts(access(owner), messages, [], wire=True)
    assert 'a/first.csv' not in str(wire) and 'b/second.csv' in str(wire)
    first.write_text('changed\nafter listing\n')
    selections = ResourceSelections()
    selections.restore(owner, messages)
    call = resolve_file_call(owner, 'file_delete', {'resource_refs':sorted(selections.image_references[compute_fid('o1','a/first.csv')])},
                             files=files, selections=selections)
    with pytest.raises(FileTargetError, match='RESOURCE_CHANGED'):
        call.targets[0].validate()


async def test_recursive_results_distinguish_directory_matches_from_files(fixture):
    owner, _, create = fixture
    empty(owner)
    create('相关/相关.csv')
    create('其他/相关.csv')
    result = await owner.execute('file_search', {'scope':'workspace','keyword':'相关'})
    assert '2 个文件、1 个目录' in result.summary
    assert len(listing_references(result.summary)) == 2
    assert '相关/相关.csv' in result.summary and '其他/相关.csv' in result.summary
    assert '所有可检索文件均已列出' in result.summary
    assert '直属条目已全部列出' in result.summary
    assert '覆盖核对：上面 2 个文件' in result.summary.rsplit('resource_ref:', 1)[1]
    create('相关/not-matched.csv')
    partial = await owner.execute('file_search', {'scope':'workspace','keyword':'相关'})
    assert '所有可检索文件均已列出' not in partial.summary
    assert '直属条目已全部列出' not in partial.summary
    assert '覆盖核对' not in partial.summary
    assert partial.metadata['coverage'] == 'complete'
    assert '仅包含匹配项' in partial.summary.split('[目录]', 1)[0]


async def test_exhaustive_search_claim_limited_to_granted_directory(fixture):
    owner, _, create = fixture
    empty(owner)
    create('approved/a.csv')
    create('outside/z.csv')
    subtree = await owner.execute('file_search', dict(scope='workspace', path='approved', keyword='csv'))
    assert '整个获准工作区' not in subtree.summary
    assert '本次检索目录内的获准范围' in subtree.summary
    owner.resource_access_boundary = grant(directories=('approved',))
    for path in ('.', 'approved'):
        result = await owner.execute('file_search', dict(scope='workspace', path=path, keyword='csv'))
        header = result.summary.split('[文件]', 1)[0]
        assert '整个获准工作区' not in header
        assert '可检索文件总数 1，已列出 1，未列出 0' in header
        assert 'outside' not in result.summary
        assert len(listing_references(result.summary)) == 1


async def test_filter_and_truncation_never_claim_inventory(fixture, monkeypatch):
    owner, _, create = fixture
    empty(owner)
    create('a.csv')
    create('b.txt')
    filtered = await owner.execute('file_search', dict(scope='workspace', file_pattern='*.csv'))
    assert '仅包含匹配项' in filtered.summary
    assert '未列出 0' not in filtered.summary
    monkeypatch.setattr('services.file_executor._MAX_SEARCH_RESULTS', 1)
    truncated = await owner.execute('file_search', dict(scope='workspace', file_pattern='*'))
    assert truncated.metadata['coverage'] == 'partial'
    assert '结果不完整' in truncated.summary.split('[文件]', 1)[0]
    assert '未列出 0' not in truncated.summary
    assert '覆盖核对' not in truncated.summary
    assert '所有可检索文件均已列出' not in truncated.summary


async def test_only_exact_visible_labels_are_projected_as_data(fixture):
    owner, files, create = fixture
    empty(owner)
    resolver = FileTargetResolver(owner, files, scope='workspace', action='list')
    paths = ['a/secret-in-filename.csv', 'b/report.csv']
    refs = [resolver.reference(create(path)) for path in paths]
    a, b = [compute_fid(owner.org_id, path) for path in paths]
    messages = await reload_history([step('\n'.join('resource_ref: '+ref for ref in refs)),
                                    dict(type='text', text=f'| 1 | {b} |\nignored_{a}_other')])
    wire, _ = project_workspace_receipts(access(owner), messages, [], wire=True)
    assert paths[0] not in str(wire) and paths[1] in wire[0]['content']
    assert wire[1]['role'] == 'system'
    assert all(x not in wire[1]['content'] for x in paths + refs + [a,b])
    denied = access(owner)
    denied.resource_access = grant(paths=(paths[0],)).as_dict()
    restricted, _ = project_workspace_receipts(denied, messages, [], wire=True)
    assert len(restricted) == 1 and not any(p in str(restricted) for p in paths)


def test_explicit_numeric_cells_only_never_guess_from_labels_or_prose():
    from services.agent.file_listing_archive import _display_labels
    assert _display_labels(
        '| 16 | report 116 | fid_1234abcd |\n'
        '15 | report | fid_12340000\n'
        '请读17号 fid_abcdef12\n'
        '| 5 | report | fid_12340000 |\n'
        '| 5 | report | fid_abcdeabc |\n'
        '| 6 | report | fid_12340000 | fid_abcdeabc |'
    ) == {'16':'fid_1234abcd', '15':'fid_12340000', '5':None, '6':None}

    assert _display_labels(
        '1 | A | fid_1234abcd\n1 | B | 未提供\n2 | fid_1234abcd | 未提供\n'
        '3 | 无编号\n3 | C | fid_aaaa1234'
    ) == {'1': None, '2': None, '3': None}


async def test_display_calls_include_text_but_exclude_duplicate_numbers(fixture):
    import json

    owner, files, create = fixture
    empty(owner)
    resolver = FileTargetResolver(owner, files, scope='workspace', action='list')
    paths = ['a/report.csv', 'b/report.txt', 'c/report.csv']
    refs = [resolver.reference(create(path)) for path in paths]
    a, b, c = [compute_fid(owner.org_id, path) for path in paths]
    text = f'1 | A | {a}\n2 | B | {b}\n3 | C | {c}\n3 | A | {a}'
    history = await reload_history([step('\n'.join('resource_ref: ' + ref for ref in refs)),
                                    dict(type='text', text=text)])
    wire, _ = project_workspace_receipts(access(owner), history, [], wire=True)
    rows = [json.loads(line) for line in wire[0]['content'].splitlines()[-3:]]
    assert rows[1] == {'file_id': b, 'path': paths[1]}
    assert json.loads(wire[1]['content'].splitlines()[-1]) == {'1': {'file_id':a}, '2': {'file_id':b}}


def test_display_calls_and_count_only_include_rows_within_budget(monkeypatch):
    import json

    from services.agent.file_listing_archive import project_listing

    paths = [f'{i}/' + 'x' * 180 + '.csv' for i in range(80)]
    visible = [('list', path, str(i)) for i, path in enumerate(paths)]
    monkeypatch.setattr('services.file_resources._visible_sources', lambda *_: (visible, True))
    content = '\n'.join(f'{i} | report | {compute_fid("org", path)}'
                        for i, path in enumerate(paths, 1))
    message = dict(role='assistant', content=content, _workspace_sources={'list': ['ref']})
    calls = {}
    projected = project_listing(message, SimpleNamespace(org_id='org'), calls)
    note, *lines = projected['content'].removeprefix(content + '\n\n').splitlines()
    assert 0 < len(lines) < len(paths)
    assert f'共 {len(lines)} 个' in note and '部分' in note
    expected = {}
    for line in lines:
        row = json.loads(line)
        expected[str(paths.index(row['path']) + 1)] = {'file_id':row['file_id']}
    assert calls == expected
