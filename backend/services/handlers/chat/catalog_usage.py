"""Explain one current tool shape without loading it or dispatching any action."""
from copy import deepcopy

from services.task_execution.reducer import digest
from services.tools.mcp_spec import managed_binding
from services.tools import ToolPolicy
from services.tools.model_contracts import describe_offer, narrow_read_offer
from services.tools.definitions.usage import checked_guide

from . import discovery
from .content_tools import offer_summary, visible_offer


def usage(context, args, *, scope, registry, offers, hosted, blocked, restricted, pending_revision):
    name, action = args['tool'], args.get('action')
    unavailable = {'ok': False, 'mode': 'usage', 'error': 'unavailable'}
    spec = registry.get(name)
    if spec is None:
        return unavailable
    blocked = discovery.blocked_names(registry, offers, hosted, blocked, restricted)
    policy = ToolPolicy(registry)
    visible = visible_offer(spec, context, registry=registry, policy=policy, blocked=blocked, offers=offers)
    if visible is None:
        return unavailable
    description, actions, _ = visible
    if action is not None and (not actions or action not in actions):
        return unavailable
    selected = {action: actions[action]} if action else actions
    description = spec.describe_usage(context, selected) or description
    status = discovery.offer_status(spec, offers, hosted, pending_revision)
    version = discovery.definition_version(spec)
    page = dict(ok=True, mode='usage', tool=name, status=status, example_status='missing',
                description=offer_summary(description))
    if action is not None:
        page['action'] = action
    if status == 'hosted':
        page.update(description='由本轮供应商托管，没有本地调用参数。', example_status='hosted')
    elif status == 'ready':
        live = narrow_read_offer({'function': offers[name]}, registry, context, policy)
        if not live or 'parameters' not in live['function']:
            return unavailable
        parameters = deepcopy(live['function']['parameters'])
        if actions:
            description = describe_offer(spec, context, selected, parameters=parameters)
            if description is None:
                return unavailable
            description = spec.describe_usage(context, selected, parameters) or description
            page['actions'] = selected
        parameters.pop('examples', None)
        page['parameters'] = parameters
        page['description'] = description
        if managed_binding(spec):
            if live['function'] != spec.to_schema()['function']:
                return unavailable
            sample = spec.usage_example(parameters)
            if sample is not None:
                page.update(example_status='verified', examples={'untrusted_data': True, 'valid': sample})
        else:
            guide = checked_guide(name, action, parameters, version=version, version_of=discovery.definition_version)
            if guide:
                page.update(guide, example_status='verified')
    else:
        page['notice'] = '本轮未提供此调用定义，目录说明不会加载工具。'
    page['version'] = digest([version, page])
    return page
