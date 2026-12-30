"""A read may retrieve the attachment without creating a workspace copy."""
import json

import pytest

from services.handlers.chat.tool_loop import request_rejections
from services.tools import ToolPolicy, build_legacy_catalog
from services.tools.model_contracts import offered_schema
from tests.test_tool_policy import context


@pytest.mark.parametrize('limit', ['read', None])
@pytest.mark.parametrize('copy', [True, False, None])
def test_copy_scope(limit, copy):
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    scope = context(action_limit=limit, feature_flags={'knowledge_refs_present': True})
    name = 'knowledge_read'
    args = dict(root_handle='root', item_handles=['file'])
    if copy is not None:
        args['materialize'] = copy
    call = dict(name=name, arguments=json.dumps(args), id='attempt')
    denied = request_rejections([call], scope, registry=registry)
    decision = policy.decide(name, scope, args)
    restricted = limit == 'read' and copy is True
    assert ('attempt' in denied) == restricted
    assert decision.outcome == ('deny' if restricted else 'allow')
    assert not decision.cacheable
    schema = offered_schema(registry.require(name), scope, policy)
    assert ('materialize' in json.dumps(schema)) == (limit is None)
    assert 'materialize' in registry.require(name).schema['function']['parameters']['properties']


@pytest.mark.parametrize('name', ['local_total', 'sum_values'])
async def test_controlled_calculation_and_optional_outputs(name):
    """Only the isolated adapter implements this contract. No sandbox inference."""
    from dataclasses import replace
    from services.tools import ToolCall, ToolRegistry
    from services.tools.dispatcher import ToolDispatcher
    from services.tools.execution import ToolExecutionService

    original = build_legacy_catalog().require('knowledge_read')
    flags = ('write_file', 'export', 'connect', 'send', 'charge')
    rules = replace(original.policy_rules, optional_effects=tuple((key, key, '') for key in flags))
    schema = {'type': 'function', 'function': {'name': name, 'description': '求和', 'parameters': {
        'type': 'object', 'additionalProperties': False, 'required': ['values'],
        'properties': {'values': {'type': 'array', 'items': {'type': 'integer'}},
                       **{key: {'type': 'boolean'} for key in flags}}}}}
    spec = replace(original, name=name, schema=schema, handler_key=name, policy_rules=rules)
    registry = ToolRegistry([spec])
    scope = context(action_limit='read', feature_flags={'knowledge_refs_present': True})
    entries = []

    async def calculate(args):
        entries.append(args)
        return str(sum(args['values']))

    service = ToolExecutionService(registry, ToolDispatcher({('legacy', name): calculate}))
    params = offered_schema(spec, scope, service.policy)['function']['parameters']
    assert set(params['properties']) == {'values'}
    args = {'values': [17, 25]}
    ok = await service.execute(ToolCall('ok', name, args), scope)
    assert ok.raw == '42'
    for key in flags:
        for value in (True, 1, None):
            result = await service.execute(ToolCall(f'{key}-{value}', name, {**args, key: value}), scope)
            assert result.execution.status == 'not_started'
            assert result.error.kind == 'REQUEST_ACTION_RESTRICTED'
    assert entries == [args]


def test_retry_only_removes_options():
    from services.tools.model_contracts import narrow_read_offer
    registry = build_legacy_catalog()
    policy = ToolPolicy(registry)
    scope = context(action_limit='read')
    for name in ('knowledge_read', 'manage_scheduled_task', 'agent_reach'):
        spec = registry.require(name)
        initial = spec.to_schema()
        current = narrow_read_offer(initial, registry, scope, policy)
        assert current == offered_schema(spec, scope, policy)
        assert initial == spec.to_schema()
        assert narrow_read_offer(current, registry, scope, policy) == current


def test_preflight_cannot_materialize_and_name_only_grant_requires_review():
    from services.scheduler.task_submission import readonly_tool_scope
    reg = build_legacy_catalog()
    policy = ToolPolicy(reg)
    name = 'knowledge_read'
    scope = context(execution_mode='preflight', task_id='task', authorized_tool_names={name},
                    authorization_snapshot={'version': 1, 'allowed_tools': [name]},
                    feature_flags={'knowledge_refs_present': True})
    args = dict(root_handle='root', item_handles=['file'])
    assert policy.decide(name, scope, args).outcome == 'allow'
    assert policy.decide(name, scope, {**args, 'materialize': True}).reason == 'preflight_forbidden'
    assert 'materialize' not in json.dumps(offered_schema(reg.require(name), scope, policy))
    for mixed in (name, 'file_analyze', 'code_execute'):
        assert not readonly_tool_scope({'version': 1, 'allowed_tools': [mixed]})
    assert readonly_tool_scope({'version': 1, 'allowed_tools': ['file_search']})


async def test_only_prebound_fragment_is_available_under_partial_read():
    from dataclasses import replace
    from services.tools import ToolCall, ToolRegistry
    from services.tools.dispatcher import ToolDispatcher
    from services.tools.execution import ToolExecutionService

    original = build_legacy_catalog().require('knowledge_outline')
    scope = context(action_limit='partial_read', feature_flags={'knowledge_refs_present': True})
    schema = {'type': 'function', 'function': {'name': 'selected_fragment', 'description': '仅返回已绑定的片段',
              'parameters': {'type': 'object', 'properties': {}, 'additionalProperties': False}}}
    spec = replace(original, name='selected_fragment', handler_key='selected_fragment', schema=schema,
                   policy_rules=replace(original.policy_rules, action_rule='prebound_read'))
    reg = ToolRegistry([original, spec])
    entries = []

    async def fragment(args):
        entries.append(args)
        return '月份,数量'

    service = ToolExecutionService(reg, ToolDispatcher({('legacy', spec.handler_key): fragment}))
    assert reg.check_access(spec.name, scope, policy=service.policy).allowed
    calls = [dict(id='header', name=spec.name, arguments='{}'),
             dict(id='other', name=spec.name, arguments='{"path":"other"}'),
             dict(id='full', name=original.name, arguments='{}')]
    denied = request_rejections(calls, scope, registry=reg)
    assert set(denied) == {'other', 'full'}
    assert '局部' in denied['full'][3]
    for row in calls:
        result = await service.execute(ToolCall(row['id'], row['name'], json.loads(row['arguments'])), scope)
        if row['id'] == 'header':
            assert result.raw == '月份,数量'
        else:
            assert result.execution.status == 'not_started'
    assert entries == [{}]
