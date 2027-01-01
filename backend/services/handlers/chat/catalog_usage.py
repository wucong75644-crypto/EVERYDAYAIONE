"""Explain one current tool shape without loading it or dispatching any action."""
from copy import deepcopy

from services.task_execution.reducer import digest
from services.tools.mcp_spec import managed_binding
from services.tools import ToolPolicy
from services.tools.model_contracts import describe_offer, narrow_read_offer
from services.tools.definitions.usage import checked_guide

from . import discovery
from .content_tools import offer_summary, visible_offer


def _control_offer(name, offers):
    """A sampled host control has a schema, but no catalog grant or capability ID."""
    from services.skills.runtime import SKILL_CONTROL_TOOLS
    from services.task_execution.direct_loop import RESUME_SCHEMA
    from services.task_execution.model_bridge import TASK_CONTROL_TOOLS
    from services.task_execution.request_resolution import SELECT
    from .content_tools import CONTROLS
    if (name not in CONTROLS and name not in TASK_CONTROL_TOOLS and name not in SKILL_CONTROL_TOOLS
            and name not in (SELECT, RESUME_SCHEMA['function']['name'])):
        return None
    tool = offers.get(name)
    if tool and tool.get('name') == name and isinstance(tool.get('parameters'), dict):
        return tool
    return None


def usage(context, args, *, scope, registry, offers, hosted, blocked, restricted, pending_revision):
    name, action = args['tool'], args.get('action')
    unavailable = {'ok': False, 'mode': 'usage', 'error': 'unavailable'}
    spec = registry.get(name)
    if context.authorization_snapshot.get('access_denied_reason'):
        return unavailable
    if spec is None:
        tool = _control_offer(name, offers)
        if not tool or action is not None or name in blocked or name.casefold() in hosted:
            return unavailable
        page = dict(ok=True, mode='usage', tool=name, status='ready', example_status='missing',
                    description=tool.get('description', ''), parameters=deepcopy(tool['parameters']),
                    notice='本轮控制工具。仅按当前参数使用，没有可声明的业务能力标识。')
        embedded = page['parameters'].get('examples')
        from .control_usage import checked_control_guide
        guide = checked_control_guide(name, page['parameters'])
        if guide and name != 'respond_without_execution':
            page.update(guide, example_status='verified')
        else:
            if isinstance(embedded, list) and embedded:
                page.update(example_status='embedded', notice=page['notice'] + '参数内有格式示例，未作正反例成对验证。')
            if guide:
                # Only attest the synthetic clarification, never live delivery IDs.
                page['checked_pair'] = dict(guide, example_status='verified')
        page['version'] = digest(page)
        return page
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
    page.update(discovery.capability_fields(spec, status))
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
            from .media_usage import projected_guide
            guide = checked_guide(name, action, parameters, version=version,
                                  version_of=discovery.definition_version, projection=projected_guide)
            if guide:
                page.update(guide, example_status='verified')
    else:
        page['notice'] = '本轮未提供此调用定义，目录说明不会加载工具。'
    page['version'] = digest([version, page])
    return page
