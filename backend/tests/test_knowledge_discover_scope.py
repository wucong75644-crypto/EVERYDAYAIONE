"""Knowledge discovery uses the current task and authorized roots, never the retired store."""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config import get_settings
from core.exceptions import AppException
from services.agent.tool_executor import ToolExecutor
from services.handlers.chat.content_tools import discover
from services.knowledge_workspace import chat
from tests.tool_runtime_support import IdentityDB


@pytest.fixture
def executor(monkeypatch):
    settings = get_settings()
    for key in ('knowledge_workspace_enabled', 'knowledge_default_scope_enabled',
                'knowledge_derivation_enabled', 'kb_legacy_search_enabled'):
        monkeypatch.setattr(settings, key, True)
    monkeypatch.setattr(settings, 'knowledge_workspace_user_ids', '')
    monkeypatch.setattr(settings, 'knowledge_workspace_org_ids', '')
    return ToolExecutor(IdentityDB(), 'u1', 'conv1', 'o1', task_id='task1', tool_entrypoint='model')


def test_discovery_matches_internal_purposes_only(executor):
    runtime = executor.tool_runtime
    context = runtime.context()

    def lookup(term):
        return {item['name'] for item in discover(context, term, registry=runtime.registry)}

    for term in ('联网', '联网搜索'):
        assert 'knowledge_discover' not in lookup(term), term
    for term in ('内部知识', '知识快照', '知识库', '知识发现', '历史方法', '使用习惯', 'knowledge_discover'):
        assert 'knowledge_discover' in lookup(term), term
    assert 'search_knowledge' not in lookup('search_knowledge')
    offered = {item['function']['name']: item['function'] for item in runtime.advertised(
        discovered_names={'knowledge_discover', 'search_knowledge'})}
    assert 'knowledge_discover' in offered
    assert 'search_knowledge' not in offered
    parameters = offered['knowledge_discover']['parameters']
    assert parameters['required'] == ['query']
    query = parameters['properties']['query']
    assert (query['type'], query['minLength'], query['maxLength']) == ('string', 2, 500)
    assert '只查内部，不联网' in query['description']
    assert '不能用用户或空间 ID 指定授权范围' in query['description']


@pytest.mark.asyncio
async def test_discovery_reopens_only_the_original_input_and_rechecks_access(executor, monkeypatch):
    refs = [{'root': {'kind': 'container', 'id': 'container1'}}]
    roots = [{'handle': 'scope1', 'title': '合同'}]
    saved = {'id': 'snap1', 'snapshot': {'refs': refs, 'roots': roots, 'items': []}}
    visible = True
    lookups = []

    @contextmanager
    def cursor():
        # Simulate stored rows only. KnowledgeRun performs snapshot and root validation.
        def execute(sql, args):
            if 'public.tasks' in sql:
                assert args == ('task1', 'conv1', 'u1', 'o1')
                row = {'input_message_id': 'input1'}
            elif 'public.messages' in sql:
                assert args == ('input1', 'conv1')
                row = {'knowledge_refs': refs}
            elif 'pg_advisory_xact_lock' in sql:
                return
            elif 'public.kb_read_snapshots' in sql:
                assert args == ('input1', 'conv1')
                lookups.append(args)
                row = saved
            elif 'public.kb_containers' in sql:
                assert args[0] == 'container1'
                row = {'id': 'container1'} if visible else None
            elif 'public.kb_read_receipts' in sql:
                assert args == ('snap1',)
                return
            else:
                pytest.fail(f'unexpected discovery query: {sql}')
            db.fetchone.return_value = row

        db = Mock()
        db.execute.side_effect = execute
        db.fetchall.return_value = []
        yield db

    repo = SimpleNamespace(cursor=cursor, scope=SimpleNamespace(actor_user_id='u1'))
    repository = Mock(return_value=repo)
    monkeypatch.setattr(chat, 'repository', repository)
    for query in ('查找合同', '改查其他项目'):
        result = await executor.tool_runtime.execute('knowledge_discover', {'query': query})
        assert result.status == 'success'
        assert json.loads(result.raw.summary)['roots'] == roots
    assert lookups == [('input1', 'conv1')]
    repository.assert_called_once_with(executor.db, 'u1', 'o1')

    visible = False
    with pytest.raises(AppException) as denied:
        await executor._knowledge_discover({'query': '查找合同'})
    assert denied.value.code == 'KNOWLEDGE_NOT_FOUND'


@pytest.mark.asyncio
async def test_ineligible_actor_cannot_reopen_bound_root(executor, monkeypatch):
    executor.knowledge_run = Mock()
    monkeypatch.setattr(get_settings(), 'knowledge_workspace_org_ids', 'other-org')
    assert not discover(executor.tool_runtime.context(), 'knowledge_discover')
    with pytest.raises(AppException) as denied:
        await executor._knowledge_discover({'query': '查找合同'})
    assert denied.value.code == 'KNOWLEDGE_NOT_FOUND'
    executor.knowledge_run.introduction.assert_not_called()


@pytest.mark.asyncio
async def test_retired_entry_stays_disabled_even_with_legacy_flag(executor):
    result = await executor.tool_runtime.execute('search_knowledge', {'query': '合同'})
    assert result.execution.status == 'not_started'
    legacy = await executor._search_knowledge({'query': '合同'})
    assert legacy.status == 'error'
    assert legacy.error_message == 'LEGACY_KNOWLEDGE_DISABLED'
    assert legacy.metadata['retryable'] is False
