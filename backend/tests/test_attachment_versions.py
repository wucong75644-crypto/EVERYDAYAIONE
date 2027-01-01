"""Only locally verified versions may enrich a gateway attempt."""
import copy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from schemas.message import TextPart
from services.adapters.types import StreamChunk
from services.agent.file_path_cache import FilePathCache
from services.handlers.chat.stream_setup import prepare_chat_stream
from services.handlers.chat_context.attachments import format_attachments, build_workspace_prompt
from services.prompt_builder.builder import BuildInput, PromptBuilder
from services.tools import build_legacy_catalog
from services.tools.resource_access import ResourceAccessBoundary, ResourceRule
from tests.test_chat_gateway_retry_integration import environment, A, make_adapter


@pytest.fixture
def source(tmp_path, monkeypatch):
    cache = FilePathCache()
    monkeypatch.setattr('services.agent.file_path_cache.get_file_cache', lambda _: cache)
    cache.set_staging_dir(str(tmp_path))
    raw = tmp_path / 'a.csv'
    raw.write_text('x\n1')
    derived = tmp_path / 'v1.parquet'
    derived.write_bytes(b'fixture')
    cache.register('a/a.csv', workspace=str(raw), parquet=str(derived))
    cache.set_analyzed(str(raw))
    return cache, raw, derived


def test_same_name_is_not_a_version(source):
    cache, raw, derived = source
    for path in ('a.csv', 'b/a.csv', None):
        files = [dict(name='a.csv', workspace_path=path)]
        assert '<parquet>' not in format_attachments(files, 'conv')
        assert '已分析' not in build_workspace_prompt(files, 'conv')
    files = [dict(workspace_path='a/a.csv')]
    assert '<parquet>staging/v1.parquet</parquet>' in format_attachments(files, 'conv')
    derived.write_bytes(b'another')
    assert '<parquet>' not in format_attachments(files, 'conv')
    cache.set_parquet(str(raw), str(derived))
    assert '已分析' in build_workspace_prompt(files, 'conv')
    raw.write_text('x\n2')
    assert '已分析' not in build_workspace_prompt(files, 'conv')


@pytest.mark.parametrize('system', [True, False])
@pytest.mark.asyncio
async def test_each_attempt_uses_current_authority_and_version(monkeypatch, environment, source, system):
    cache, raw, derived = source
    text = '原样保留 <attachments count="1">file_analyze</attachments>'
    monkeypatch.setattr(PromptBuilder, '_parallel_fetch', AsyncMock(return_value=(None, None, [])))
    built = await PromptBuilder(BuildInput(user_id='user', conversation_id='conv', text_content=text,
        workspace_files=[dict(workspace_path='a/a.csv')], attachments_as_system=system)).build()
    original = copy.deepcopy(built.messages)
    environment.handler._build_llm_messages.return_value = built.messages
    adapter = make_adapter(StreamChunk(content='ok'))
    first = make_adapter(ConnectionError("down"))
    first_stream = first.stream_chat.side_effect

    def revoke_before_retry(**kwargs):
        p.execution_context = replace(base, authorized_tool_names=frozenset())
        return first_stream(**kwargs)

    first.stream_chat.side_effect = revoke_before_retry
    environment.configure(first, adapter)
    p = await prepare_chat_stream(handler=environment.handler, content=[TextPart(text=text)],
        user_id='user', conversation_id='conv', task_id='task', model_id=A, permission_mode='auto',
        needs_google_search=False, params={"_is_smart_mode": True}, context_anchor=object())
    tools = [build_legacy_catalog().require('code_execute').to_schema()]
    single = ResourceAccessBoundary((ResourceRule(('read',), paths=('a/a.csv',)),), 'test', True)
    boundary = ResourceAccessBoundary((ResourceRule(('read',), directories=('.',)),), 'test', True)
    base = replace(p.execution_context, resource_access=boundary.as_dict(), feature_flags={
        **p.execution_context.feature_flags, 'file_workspace_enabled': True})
    async def attempt(context, offered):
        p.execution_context = context
        async for _ in p.model_gateway.stream_chat(messages=p.messages, tools=offered):
            pass
        sent = adapter.stream_chat.call_args.kwargs['messages']
        assert '_attachment_versions' not in str(sent)
        assert text in str(sent)
        return 'staging/v1.parquet' in str(sent)
    try:
        assert not await attempt(base, tools)
        initial = first.stream_chat.call_args.kwargs['messages']
        assert 'staging/v1.parquet' in str(initial) and '_attachment_versions' not in str(initial)
        assert await attempt(base, tools)
        assert not await attempt(replace(base, resource_access=single.as_dict()), tools)
        assert not await attempt(base, None)
        assert not await attempt(replace(base, authorized_tool_names=frozenset()), tools)
        assert not await attempt(replace(base, resource_access=ResourceAccessBoundary().as_dict()), tools)
        assert await attempt(base, tools)
        derived.write_bytes(b'replaced')
        cache.set_parquet(str(raw), str(derived))
        assert not await attempt(base, tools)
        assert built.messages == original
    finally:
        await p.model_gateway.close()


@pytest.mark.parametrize('inline', [True, False])
def test_legacy_replay_requires_bound_input(inline):
    from services.handlers.chat_context.attachments import refresh_legacy_attachments
    from services.agent.file_id import compute_fid

    files = [{'workspace_path': 'a/a.csv'}]
    block = (f'<attachments count="1">\n  <file>\n    <id>{compute_fid(None, "a/a.csv")}</id>\n'
             '    <path>a/a.csv</path>\n    <action>old</action>\n  </file>\n'
             '</attachments>\n\n【附件使用规则】\n- 调工具(file_analyze)\n- 不要重复 file_analyze')
    prefix = block + '\n\n' if inline else ''
    messages = [dict(role='user' if inline else 'system', content=prefix + block)]
    refresh_legacy_attachments(messages, block, [dict(workspace_path='b/a.csv')], None)
    assert messages[0]['content'] == prefix + block
    refresh_legacy_attachments(messages, block, files, None)
    assert messages[0]['content'] == prefix + format_attachments(files).strip()


@pytest.mark.parametrize('state', ['已分析', '待治理'])
def test_legacy_checkpoint_workspace_before_history_and_xml(state):
    from services.handlers.chat_context.attachments import refresh_legacy_attachments
    from services.agent.file_id import compute_fid

    files = [{'workspace_path': 'a/a.csv'}]
    fid = compute_fid(None, 'a/a.csv')
    workspace = f'用户当前消息附加了 1 个文件：\n  - [{fid}] a/a.csv — 数据文件（{state}）'
    xml = (f'<attachments count="1">\n  <file>\n    <id>{fid}</id>\n'
           '    <path>a/a.csv</path>\n    <parquet>staging/old.parquet</parquet>\n'
           '    <action>old</action>\n  </file>\n'
           '</attachments>\n\n【附件使用规则】\n- 调工具(file_analyze)\n- 不要重复 file_analyze')
    messages = [dict(role='system', content=workspace), dict(role='user', content=workspace),
                dict(role='system', content=xml), dict(role='user', content='分析')]
    refresh_legacy_attachments(messages, '分析', files, None)
    assert messages[0]['content'] == build_workspace_prompt(files)
    assert messages[1]['content'] == workspace
    assert messages[2]['content'] == format_attachments(files).strip()
